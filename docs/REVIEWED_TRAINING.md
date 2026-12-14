# Reviewed local-data training

AtlasPM can train its tabular and PyTorch sequence models on an exact locally prepared dataset after an authenticated operator review. The ordinary synthetic trainer, exploratory V5/V6 preparation, live order permissions and model promotion gates retain their defaults. No external data was certified or used to train a model during the offline implementation tests.

The admission scope binds the dataset bytes and parsed content, six evidence files, normalized model configuration, trainer source hashes, Python and numerical dependency versions. A reviewer distinct from the requester must accept all six evidence categories. Approval expires within 30 days and can be revoked. Inputs, evidence, code, dependencies, expiry and revocation are checked before fitting and again before publishing its result. Changes require a new request and review.

An operator signature establishes authorization from the configured local reviewer. It does **not** prove that a vendor supplied authentic observations, that rights are sufficient, or that historical coverage is complete. The reviewer must establish those facts from the evidence. Merely adding `true` fields, an exploratory data report, or a self-authored manifest cannot activate this path. No signing key or reviewer is configured by the software.

## Input and evidence

Store all files under the checkout's ignored `local_data/` tree. Symlinks are rejected. The dataset JSON is bounded to 32 MiB, 5,000 sessions, 500,000 rows, 10,000 assets per session and 128 features. Larger data must be split into separately reviewed scopes; the existing synthetic Parquet reader is not silently repurposed for real data.

The reviewed panel schema is:

```text
mode: "reviewed"
synthetic_fixture: false
data_origin: "external_data"
providers: [one or more explicit provider names]
feature_names: [ordered causal feature names]
sessions:
  - date: YYYY-MM-DD
    close_at: timezone-aware ISO timestamp
    assets:
      - security_id: conid:<positive integer> or ISIN:<12-character identifier>
        source: one of providers
        observed_at: timezone-aware ISO timestamp
        available_at: timezone-aware ISO timestamp
        close: finite positive, consistently adjusted research close
        features: mapping containing exactly feature_names
```

Each session must be chronologically ordered; each asset's observation and availability must precede that session's close. Duplicate identities, unknown providers, nonfinite numbers and future features are rejected. The identity label is retained through labels, purged folds, predictions and artifacts; it is never rewritten as a synthetic identity. The reviewer must verify the selected price adjustment convention, delisting treatment and factor history in the submitted evidence. The kernel does not invent corporate-action adjustments or missing returns.

For **software tests only**, use `synthetic_fixture: true`, `data_origin: "deterministic_test_fixture"`, and the sole provider/source `deterministic_test_fixture`. Results then explicitly report `real_data_training_performed: false`. Generated fixtures must never be classified as external data.

The evidence mapping JSON must contain all six keys with local file paths:

- `data_rights`: licensed local processing, retention and model-training rights for this scope.
- `point_in_time`: publication/availability timing and historical revision handling.
- `security_identity`: effective-dated security identities and universe membership.
- `corporate_actions`: split/dividend adjustment convention and reconciliations.
- `delistings`: survivorship and terminal-return treatment, including documented exclusions.
- `quality_review`: data-quality results, anomalies, remediation, feature completeness and coverage.

Each evidence file is bounded to 16 MiB. Hash validation detects alteration; it is not independent evidence authentication.

A minimal configuration file can contain:

```json
{
  "horizon": 5,
  "minimum_train_sessions": 60,
  "test_sessions": 20,
  "embargo_sessions": 1,
  "ridge_alpha": 1.0,
  "models": ["ridge", "historical_mean"],
  "seed": 42,
  "array_budget_mib": 64,
  "training_window_sessions": null,
  "entry_lag_sessions": 0
}
```

Supported tabular models reuse the existing implementations: Ridge, historical mean, Elastic Net, Random Forest, LightGBM, XGBoost, CatBoost and MLP. Install the corresponding optional dependencies. LSTM, GRU and Transformer require the research-deep extra and an approved trailing window of 2–252 sessions. See the [model training guide](../ATLASPM_MODEL_TRAINING_GUIDE.md) for the signed parallel worker budget, checkpoint scope, adaptive ensemble and drift review. Direct admission of arbitrary factor-lake partitions stays blocked. Horizon is a count of observed sessions, not a calendar-day conversion. An entry lag of one changes the label to the next-session-close entry convention; it does not create executable orders.

## Export from the existing factor store

The existing factor store can produce the typed panel directly. No Python code
or manual feature JSON is needed. Run normal source ingestion and factor
materialization first, and ingest dated identity claims with the existing
security-master workflow. The identity ledger must resolve selected symbols to
`conid:` or `ISIN:` identities known before each observation date.

Supply a provider/evidence-backed CSV with the exact columns:

```text
symbol,trade_date,observed_at,available_at,decision_at
```

There must be one row per selected factor symbol/date. `observed_at` is the
actual exchange closing observation timestamp. `available_at` must be the
**maximum actual availability of every input used in the selected feature row**;
`decision_at` is the later, common per-session research cutoff on that same date.
Do not populate these with assumed publication times. The exporter validates
ordering and exact coverage; the reviewer must verify the receipt's provenance
and meaning. Unknown publication timing remains a blocker.

```sh
python -m atlaspm.research.reviewed_export --source sqlite --start 2020-01-02 --end 2020-01-31 --symbols AAA BBB --features ret_1d mom_5d --availability-csv local_data/review/availability.csv --output local_data/review/panel.json
```

Use `--source hf` for existing HF factors; this also reruns the existing unified
factor-lineage preflight. The selected source and its price-adjustment convention
are retained. Known corporate actions affecting selected securities block this
export until an appropriate adjusted-source review is available; the exporter
never invents split adjustments or dividend total returns.

The Gateway reads projected columns in batches of 512, with at most 128 selected
symbols, 16 factors, 367 calendar days and 50,000 output rows (25,000 by default).
Missing required sessions, unavailable factors, duplicate identities or receipts,
unknown identity, source mutation and changed evidence all block publication.
The exporter checks factor and metadata content hashes, the logical claims
ledger and its primary evidence before and after reading. It writes only a
private JSON panel and `.lineage.json` sidecar, never a replacement database.
SQLite exports also reconcile factor closes against the existing source observations and retain source-provider tags. Known synthetic/fixture source tags cannot be exported as external data. Existing different output bytes are not overwritten; identical retries are safe.

Submit the sidecar as part of the `quality_review` evidence and the actual
availability receipt as part of `point_in_time` evidence. Exporting does not
approve data. The ordinary signed request/review/train workflow below is still
required. Deterministic fixture pipelines must use `--test-fixture`; this keeps
fixture provenance explicit through export and training.

## Operator workflow

Install the numerical dependencies:

```sh
python -m pip install -e ".[portfolio,research-ml]"
```

The commands below use `local_data/research_registry.sqlite3` by default; put `--registry <path.sqlite3>` immediately after the module name to select an existing research registry. No duplicate portfolio database is created.

```sh
python -m atlaspm.research.reviewed_training request --dataset local_data/review/panel.json --config local_data/review/config.json --evidence local_data/review/evidence.json --requester research-operator
```

Record the returned `request_id`. In the reviewer's trusted environment configure `ATLASPM_DATA_REVIEWER` and `ATLASPM_DATA_REVIEW_KEY`. The key is exactly 64 lowercase hexadecimal characters representing 32 securely generated random bytes. Keep it out of Git, shell history, shared outputs, model prompts and untrusted research workers. This is the same local HMAC trust model used by existing governance review; it is not asymmetric nonrepudiation. A host that gives an untrusted worker access to the key cannot enforce reviewer separation.

Prepare the exact approval document, inspect its request ID and all bound evidence, and sign it in the review environment:

```sh
python -m atlaspm.research.reviewed_training review-template REQUEST_ID --reviewer independent-reviewer --decision APPROVE --reason "Reviewed source authenticity, license, identity, PIT and quality for this exact training scope" --valid-days 7 > local_data/review/approval.json
python -m atlaspm.research.reviewed_training sign-review --review local_data/review/approval.json > local_data/review/signature.json
python -m atlaspm.research.reviewed_training record-review --review local_data/review/approval.json --signature-file local_data/review/signature.json
python -m atlaspm.research.reviewed_training status REQUEST_ID
python -m atlaspm.research.reviewed_training train REQUEST_ID > local_data/review/training_report.json
```

Signature verification requires the configured trust key in the trusted training process. An unconfigured, mismatched or expired trust root fails closed. The local trust design is intended for an operator-controlled workstation; it does not isolate malicious code sharing that operator's OS account.

The report contains real fitted estimator metrics, purged-fold details, artifact IDs and a `research_run_id`. `training_data_authorized` records the narrow permit. Legacy `approved_for_model_training`, `model_registry_admission`, `approved_for_backtest` and execution flags remain false: neither these output predictions nor the resulting model have been admitted into a production model or formal trading strategy.

To reproduce a held-out prediction with the saved artifact:

```sh
python -m atlaspm.research.reviewed_training predict REQUEST_ID --artifact-id ARTIFACT_ID --session-date YYYY-MM-DD
```

The date must belong to the reviewed dataset and follow the artifact's latest training label. Unreviewed future observations and generic synthetic-artifact inference cannot use a reviewed artifact. This command is an inspectable inference route for reviewed research, not a live model feed.

To revoke, generate a fresh `review-template` with `--decision REVOKE`, sign it and call `record-review`. The signed predecessor prevents stale approval/revocation races. Revoked requests cannot be reapproved; submit and review a new scope when appropriate. Fitting interrupted after creating numeric artifacts may leave those content-addressed artifacts in the local registry, but revocation blocks inference and prevents publishing an approved training result. No automatic model promotion follows a successful fit or a high return.

## Validation and remaining scope

Run:

```sh
python -m unittest tests.research.test_training_reviewed_admission -v
```

The tests use clearly marked deterministic fixtures and actual Ridge fitting. They cover signed sequence training and sharded inference, exact data/evidence binding, independent configured reviewer, signature checks, expiry, revocation (including during a fit), identity and point-in-time validation, code changes, idempotency and artifact inference. They do not certify any external dataset or authorize a strategy.

V5/V6 exploratory preflights still report their unresolved source/rights/identity gaps. This implementation does not treat their receipts as certification, does not certify every existing factor-lake partition, and does not remove live backtest, Paper or live-execution gates.
