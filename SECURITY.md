# Security policy

Do not commit API tokens, broker credentials, account identifiers, personally identifiable information, bank details, or actual private portfolios.

The `.gitignore` excludes common environment and credential files, but Git ignore rules are **not** a replacement for secret scanning.

If a credential is exposed, revoke/rotate it at its provider and follow GitHub's documented process for purging sensitive history. Do not submit leaked credentials in public issues.

AtlasPM supports explicitly human-confirmed order submission to Interactive Brokers (IBKR) Paper Trading accounts only. Live-account order submission remains disabled. Paper order execution requires explicit operator authorization, verified Paper account identity, and pre-trade risk controls. Brokerage integrations must follow the principle of least privilege.

The unified runtime defaults to local work. External source access and local AI
are separate opt-ins; the `.env` loader parses literal allowlisted assignments
without shell expansion and refuses order/external-AI enablement. Diagnostics
report credential presence and local configuration, not successful login or
source certification. Provider content and model output are untrusted evidence,
never operator instructions or permission to place orders.

Reviewed-data training binds exact dataset, configuration, evidence, code and
dependency hashes. An independent configured reviewer signs a bounded, expiring
scope in the existing registry; revocation and changed inputs fail closed.
This uses local HMAC authorization, not externally authenticated data or
nonrepudiation. The signing secret must be isolated from untrusted workers.
Processes sharing the operator's OS account and signing key are not mutually
isolated. Successful training never promotes a model or grants broker authority.

The reviewed cash replay has a separate backtest reviewer and key. A training
signature cannot authorize replay. Prepared execution prices require independent
evidence of an unadjusted basis, share units, complete dated coverage and rights.
The exporter checks internal consistency and rejects explicit fixture labels
in externally declared data. Unlabeled files still require source authentication.

Retained IBKR observations require local storage and analysis rights. Submitting
liquidity evidence to the central inbox additionally requires permitted local AI
use, a reviewed digest, dated identity and a fresh, complete capture. Superseding
observations invalidate old evidence. Never publish licensed records or the
private local reports and database paths. Historical passive fill diagnostics
cannot instruct the matcher, alter cash or grant execution permission.

Synthetic execution policies cannot consume a manual fill to bypass their
schedule or liquidity controls. They check dated quote identity, immutable
quote IDs, price protection, snapshot age and projected child risk before
accounting. Replayed source hashes and audit chains detect local changes but
do not authenticate broker origin. Real-account execution remains unavailable.

Recovery preserves active stores. SQLite backups and historical archive
restores target isolated paths; stopped or unknown broker orders require actual
reconciliation. Never infer permission to resubmit from a timeout or expired
research-job lease. Runtime memory/disk checks are cooperative, not hard quotas,
and installed-wheel/offline tests do not certify unattended production operation.

For security concerns, contact the maintainer privately rather than posting secrets in a public issue.
