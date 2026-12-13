# Explicit synthetic long equity entry

The existing unified portfolio engine can open an unheld equity in its offline
cash-account simulation. It uses the existing optimizer, basket risk gate and
paper OMS. The same `new_position` contract reaches both direct `FILL` replay
and quote-driven `MATCH` execution. It does not enable IBKR orders, margin entry,
real-market security certification, model approval or live execution.

## Evidence and identity

Supply `new_positions` in the `portfolio-engine` input, keyed by every unheld
candidate symbol. Keys must exactly equal the unheld candidate universe; signals
alone cannot create executable identity. Existing held securities cannot be
redefined using this contract. The exact symbol, `SYN:<symbol>` security ID and
sector must agree with the validated candidate.

Each value has exactly these fields:

```json
{
  "schema": "atlaspm_synthetic_equity_entry_v1",
  "synthetic_fixture": true,
  "identifier": "BBB",
  "security_id": "SYN:BBB",
  "sector": "Healthcare",
  "currency": "USD",
  "source": "synthetic",
  "identity_available_at": "2026-11-20T20:00:00Z",
  "observed_at": "2026-11-20T21:00:00Z",
  "available_at": "2026-11-20T21:00:00Z",
  "mark_price": 100,
  "identity_reference": "fixture-identity-BBB-v1",
  "mark_reference": "fixture-close-BBB-v1",
  "evidence_sha256": "REPLACE_WITH_ENTRY_DIGEST"
}
```

`entry_digest` in `atlaspm.execution.equity_entry` computes SHA-256 over canonical
JSON excluding `evidence_sha256`. This is content integrity, not a signature,
provider authentication, independent review or authorization. References identify
explicitly supplied synthetic fixture evidence. Arbitrary real IDs, aliases,
broker source labels, missing references, extra fields and modified content are
rejected. No external file is fetched from a reference.

All timestamps require a timezone. Identity availability must precede or equal
mark observation; observation must precede or equal mark availability; availability
cannot exceed valuation. The observation's age must fit both ledger and risk
policy budgets. That age continues to increase through the journal; acceptance
at preflight does not guarantee a later fill remains fresh.

## Existing portfolio CLI

This example replaces an existing fixture holding with cash, supplies its
explicit new-entry evidence, and invokes the real portfolio-to-OMS path:

```python
import json
from pathlib import Path
from atlaspm.testing_fixtures import load
from atlaspm.execution.equity_entry import SCHEMA, entry_digest

payload = load("unified_portfolio_synthetic.json")
payload["account"]["positions"] = payload["account"]["positions"][:1]
payload["account"]["settled_cash"] += 10000
entry = {
    "schema": SCHEMA, "synthetic_fixture": True,
    "identifier": "BBB", "security_id": "SYN:BBB", "sector": "Healthcare",
    "currency": "USD", "source": "synthetic", "mark_price": 100,
    "identity_available_at": "2026-11-20T20:00:00Z",
    "observed_at": payload["as_of"], "available_at": payload["as_of"],
    "identity_reference": "fixture-identity-BBB-v1",
    "mark_reference": "fixture-close-BBB-v1",
}
entry["evidence_sha256"] = entry_digest(entry)
payload["new_positions"] = {"BBB": entry}
path = Path("local_data/portfolio_engine/new-equity-input.json")
path.parent.mkdir(parents=True, exist_ok=True)
with path.open("x", encoding="utf-8") as stream:
    json.dump(payload, stream, indent=2, allow_nan=False)
```

```bash
atlaspm portfolio-engine --file local_data/portfolio_engine/new-equity-input.json
```

A successful result is `SYNTHETIC_PAPER_CLOSED_LOOP_COMPLETE`, with actual fill
records, account reconciliation and false live/broker execution flags. Setting
`paper.fill_fraction` to `0` leaves the new symbol absent from actual positions;
`0.5` records only the whole shares actually filled. An entirely cash-funded
starting account may have no positions. It still requires evidence for every
unheld candidate.

## Basket and journal contract

For direct basket/OMS callers, place the same object in the new `BUY_EQUITY`
leg's `new_position`. Both ledger and plan must explicitly have `mode=synthetic`
and `synthetic_fixture=true`. The account must be cash, with no margin borrowing.
The exact leg, including evidence, must be present in `basket_preview.order_legs`.
There is one new-entry leg per security. A same-batch SELL or protective put cannot
borrow inventory from a proposed entry. Protective puts still require an opening
held underlying. Duplicate equity execution legs cannot reuse quote liquidity.

New-entry plans additionally require `entry_portfolio_limits`, with the same
object bound in `basket_preview.entry_portfolio_limits`:

```json
{
  "max_name_weight": 0.55,
  "min_cash_fraction": 0.19,
  "sector_limits": {"Technology": 0.6, "Healthcare": 0.6},
  "equity_sectors": {"AAA": "Technology", "BBB": "Healthcare"}
}
```

The mapping must cover exactly opening equities plus new entry legs. Supplied
opening sectors and new identity sectors must agree. The unified adapter derives
this object from its actual constraints and security mappings. Missing sector
caps mean the existing 100% cap; missing mappings or limit fields are rejected.
These are explicit simulation inputs, not independently certified classifications.

The basket validates the complete proposed state. Every actual equity BUY in a new-entry basket, including additions to an
already held equity, additionally
projects inventory, cash, liabilities, gross exposure, stress loss, name/sector
weights and spendable cash reserve before applying the child. Costs reduce net
liquidation in the denominator. MATCH uses the executable bid for risk marks.
A final legal target cannot excuse an illegal intermediate buy-before-sell state;
reduce existing holdings first when necessary. The unified adapter emits SELL
legs before BUY legs, without treating sale receivables as spendable cash. Direct fills enforce the same
new-entry risk checks, cumulative fee budget and mark-price band. Settlement
receivables never finance purchases. A violation rejects replay before a report
with that child or inventory can be returned; inputs are not modified.

The OMS gross cap accepts `0 < cap <= 4`. The portfolio adapter preserves caps
below one without raising them to one. Invalid caps remain rejected. The new evidence and portfolio-limit fields are not required for existing-position
plans; their other admission gates remain in force.

Templates do not enter the opening ledger. Only accepted actual fills insert
inventory. Marked output positions retain the security ID and original entry
contract; fill records carry its evidence digest. Prefix replay, duplicate
execution handling, partial fills, rejection/cancellation and later settlement
continue through the existing OMS. Reports preserve the synthetic evidence's
meaning and do not assert historical identity verification.

## Validation and limits

`tests/quant/test_new_equity_entry.py` exercises actual optimizer, CLI, basket,
ledger, MATCH and FILL paths. Regressions cover missing/changed identity evidence,
future/stale marks, fees, price bands, no-fill/partial inventory, all-cash starts,
shared liquidity, exact preview binding, unsettled financing, strict subunit
gross caps, and name/sector/cash violations in otherwise legal final plans.
Existing portfolio and OMS regression suites remain applicable.

This change does not recalculate volatility, beta, VaR/CVaR, historical drawdown
or correlation from each child. Those remain portfolio research checks. Entry
portfolio limits apply to every equity BUY child in a new-entry basket; SELL
reductions do not inherit these addition-only gates. Plans without a new entry
retain the legacy child-limit scope. Missing sector mappings, including for
additional delivered inventory, fail closed explicitly. The snapshots
are bounded static synthetic evidence; there is no live market refresh, real
execution authority, automatic security mapping, or authenticated brokerage state.

## From cash through model feedback

Run `atlaspm system offline` for the packaged two-security cash account.
The built-in scenario starts with zero inventory, fits two Ridge models on
disjoint synthetic annual windows, reloads the artifacts, sends predictions
through the central decision and risk checks and reconciles both long entries.
Each simulated buy must have matching identity evidence and a passing child
risk check. Later marks drive sell-only exits, settlement and attribution.
The exercise compares the matured feedback valuation to opening equity at
exit. Its temporary registry is removed after the exercise. No credentials
or external data are used.

For a custom synthetic document with the same explicit contracts, use
`atlaspm system paper --synthetic --file local_data/entry.json` for fixed
synthetic research inputs, or the numerical training path with

```sh
python -m atlaspm.framework.trained_cycle --fixture local_data/entry.json --registry local_data/trained_cycle.sqlite3
```

Both paths require coverage of the exact market universe by existing holdings
and new-position observations. An unfilled name never creates inventory.
An incomplete or rejected entry cannot finalize the feedback cycle. The
registry persists for the module command. Model-promotion and broker
permissions remain disabled.
