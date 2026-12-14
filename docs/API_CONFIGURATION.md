# External service configuration and acceptance

This guide describes the implemented adapters on the integration branch.
Configured credentials do not establish authentication, data quality, historical
coverage or trading approval. No private key or account was used for the offline
release tests. The current software gaps are recorded separately in
[the release report](../ATLASPM_FINAL_RELEASE_REPORT.md).

## One local configuration

Run `atlaspm system setup` once. It initializes existing stores and creates
`local_data/atlaspm.toml` when missing. Start from [examples/atlaspm.toml](../examples/atlaspm.toml)
and copy [.env.example](../.env.example) to ignored `.env`. Fill secrets only
on the local workstation. Existing process/vault environment values take
precedence; the file parser does not execute shell expressions.

```sh
atlaspm system doctor --env-file .env --output local_data/configuration_status.json
atlaspm market-db infrastructure-status
python -m atlaspm.data.api_gateway
```

Doctor returns the complete configured provider inventory, local dependency and
database checks, route availability, and explicit online-acceptance flags. It
makes zero network calls. Gateway process counters are observations of that
process, not persisted proof that a subscription is authorized.

All data paths, research reports, model artifacts and account captures belong
under ignored `local_data/`. The reviewed training/export interfaces reject
symlink traversal and hash exact bounded local files. Never put personal
portfolios, credentials or licensed reports in `examples/`.

## Source-specific inputs

| Source | Access category | Local configuration and software route |
| --- | --- | --- |
| SEC EDGAR / CompanyFacts / filings | Public API, no API key | `ATLASPM_SEC_USER_AGENT` contact header; `sources.sec` / `documents`, `research.fundamental_universe`; `data.sec_download` and existing disclosure job queue |
| Federal Reserve announcements | Public official announcements | `sources.fed`; existing bounded RSS/document adapter; no secret |
| Treasury Fiscal Data | Public API, no API key | `research.treasury`; existing auction downloader, registry and cash-flow readers |
| FRED / ALFRED | User API key; series rights vary | `FRED_API_KEY`, selected `research.fred_series`, and independently reviewed `ATLASPM_FRED_LOCAL_AI_SERIES` |
| IBKR | Authenticated local session and market-data entitlements | Existing Paper profile, trusted TLS CA, `ATLASPM_IBKR_MARKET_DATA_RIGHTS` and separate retention/AI rights; dedicated session and available data-line budget |
| Massive historical options | Subscription/entitlement-dependent | `MASSIVE_API_KEY`; existing `market-db fetch-option-contracts` / `fetch-option-bars` CSV and database paths |
| Unusual Whales | Licensed feed | `UW_TOKEN`, `ATLASPM_UW_RIGHTS`, retention/AI flags and request cap; `research.options` |
| XpressAPI ratings | Licensed feed | Token or username/password, token expiry, `ATLASPM_XPRESSAPI_RIGHTS`, retention/AI flags and request cap; typed `research.credit_requests` |
| Yahoo / Bloomberg news | Authorized file delivery | Rights reference and separate retention/AI flags; existing `news_intelligence` delivery contract, selected `research.news_providers` |
| Bank / Bloomberg research | Authorized file delivery | Separate `*_RESEARCH_RIGHTS` and retention/AI declarations; existing document/metadata import and typed `institutional_requests` |
| Direct ratings, index vendors, FINRA / MSRB | Vendor-specific license and wire specification | Use implemented authorized delivery contracts where available; unknown/proprietary wire schemas remain blocked. Credentials alone do not implement a missing endpoint |
| Existing HF / local factor archive | Existing files; provenance and rights require review | Existing Parquet/SQLite readers, projected batches, V5/V6 quality evidence and reviewed panel exporter; no automatic data certification |
| Local language model | Installed model with reviewed local-processing rights | `local_ai.enabled`, exact `model`, reviewed `universe`, bounded `batch_size`; explicit `--allow-local-ai` |
| Optional external evidence-only AI | Separately authorized account and processing rights | Existing OpenAI/Anthropic/Gemini adapters; not called by the unified monitor; separate explicit authorization remains required |

Public access is not a blanket data-use license. This table intentionally omits
subscription prices: review the actual vendor agreement, retention, derived-data,
model-processing and redistribution terms before configuring a paid feed.
SEC's public APIs require no API key ([official reference](https://www.sec.gov/search-filings/edgar-application-programming-interfaces));
FRED requires each application's/user's API key ([official reference](https://fred.stlouisfed.org/docs/api/api_key.html)).
Treasury's pagination and schema are documented in its
[official API guide](https://fiscaldata.treasury.gov/api-documentation/).
IBKR authentication and data permissions must be verified against the
[official Web API documentation](https://www.interactivebrokers.com/campus/ibkr-api-page/webapi-doc/).

## Read-only connection and data acceptance

Enable only the chosen sources in TOML, then make an explicit bounded attempt:

```sh
atlaspm system data-sync --env-file .env --allow-network --output local_data/data_sync_report.json
atlaspm system monitor --env-file .env --allow-network --cycles 3
```

`data-sync` performs one configured source pass and excludes AI. A missing
credential, entitlement, source-specific required identity or malformed response
must remain a recorded failure. A success for one service is not certification
of another service or of all available history.

The existing public connection check is executable after local authorization:

```sh
python -m atlaspm.data.api_gateway --smoke-treasury
python -m atlaspm.data.sec_download --cik 320193
```

These read current public data and may save permitted local evidence. They do
not approve a training dataset. Historical source certification also requires
point-in-time identity, revisions, actions, delistings and licensing evidence.
For an already-present HF interval, the existing audit entry point is:

```sh
atlaspm market-db hf-5m-certify-v5 --start-month 2020-01 --end-month 2020-01 --identity-csv local_data/review/identities.csv --actions-csv local_data/review/actions.csv --scan
```

Its output is an evidence review, and unresolved assertions remain blockers.
The separately signed exact-data admission in
[REVIEWED_TRAINING.md](REVIEWED_TRAINING.md) is required to run reviewed training.
No one-command self-attestation turns an archive into certified market data.

## IBKR Paper profile

Install and authenticate the supported local Gateway in Paper mode. Use a
dedicated session and a trusted local CA; TLS verification is not disabled.
Replace the placeholder account and path locally:

```sh
atlaspm ibkr-paper-sync --configure --account DU_REPLACE_WITH_DIGITS --ca-file local_data/ibkr/ca.pem
atlaspm ibkr-paper-sync --allow-local-gateway --cycles 1 --margin
atlaspm system paper --file local_data/reviewed-market-plan.json --allow-network --dedicated-session --cycles 1 --interval 65
```

The first placeholder intentionally fails until replaced with the actual
permitted `DU` account identifier. The unified Paper network route performs
read-only account/market/risk monitoring. Actual manual Paper orders use the
existing separate draft → What-If → confirmation → journal → reconciliation
workflow in [MARKET_CLOSE_REBALANCE.md](quant/MARKET_CLOSE_REBALANCE.md).
That sending path remains scoped to USD cash equities, whole shares and DAY
limit orders. It is not a complete multiasset live execution interface.

## Local AI

The central inbox uses the existing loopback adapter at
`http://127.0.0.1:11434/api/generate`. Install the selected compatible model
locally, configure its exact ID and an explicitly reviewed universe file, then:

```sh
atlaspm system monitor --env-file .env --allow-local-ai --cycles 3
```

Add `--allow-network` only if the same configuration also polls external feeds.
No model is downloaded automatically. Restricted evidence needs separate local
AI processing permission. The response is schema checked, tied to evidence and
expiry, and can return NO_TRADE. It cannot invent executable option identity,
prices or order authority. The numeric models and independent risk controls
retain responsibility for return, cost, position and constraint calculations.
