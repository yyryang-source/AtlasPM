# AtlasPM v0.4.4 — Offline Paper OMS Event Replay

**Research-only replay of synthetic order events. No actual brokerage orders or broker-paper orders are sent.** All brokerage preview and quote data in examples are invented.

## Windows PowerShell

~~~powershell
cd $HOME\Desktop\AtlasPM
git pull origin main
.\.venv\Scripts\python.exe -m pip install -e .
.\.venv\Scripts\python.exe -m unittest discover -s tests -v

.\.venv\Scripts\python.exe -m atlaspm.cli oms-replay --ledger examples\institutional_batch_ledger.json --plan examples\institutional_batch_plan.json --events examples\paper_oms_events.json --output local_data\paper_oms_report.json
~~~

The existing multi-asset basket MUST first pass the deterministic risk gate. The engine then reads a local sequence of fake broker events. Console output summarizes order states and cash; the full audit and fills are persisted in the Git-ignored local_data folder.

## Order lifecycle and controls

| Event | Transition | Accounting behavior |
|---|---|---|
| SUBMIT | NEW -> SUBMITTED | None |
| ACK | SUBMITTED -> ACCEPTED | None |
| FILL | Open -> PARTIALLY_FILLED / FILLED | Execute synthetic cash and position changes |
| CANCEL_REQUEST | Open -> CANCEL_REQUESTED | No undo; late fills can arrive |
| CANCELED | Open -> CANCELED | Retain previously filled quantity |
| REJECT | SUBMITTED / ACCEPTED -> REJECTED | No fill |
| UNKNOWN_OUTCOME | Open -> UNKNOWN | Freeze all subsequent event processing |
| SETTLE_SALE | Matching prior SELL fill, on a later date | Move net sale receivable into settled cash, without changing net equity |
| MATCH | Open -> same state, PARTIALLY_FILLED / FILLED, or CANCELED on expiry | Generate a bounded synthetic child fill from an explicitly synthetic quote, then use the same accounting and risk checks |
| AMEND_REDUCE | Accepted / partially filled -> same state | Reduce remaining exposure or tighten price protection; quantity/risk increases require a new approved plan |

Each event has a unique event ID, monotonic sequence, aware timestamp and approved leg ID. A FILL has an execution ID, quantity, price (except a debt repayment), and fee. Duplicate identical event IDs and repeated identical executions are idempotently ignored; conflicting duplicates, overfills, invalid status transitions and fills worse than the limit price are rejected.

The replayer checks the fully approved multi-asset plan at startup, including the mock exact-leg broker preview. An approval is only a paper contract test. The plan is rechecked on each invocation; if blocked, the replay cannot begin.

## Combined portfolio accounting

Stock, existing long-option and explicitly unencumbered Treasury sales create **unsettled receivables**, not spendable cash. Only explicit SETTLE_SALE events convert a matching sale fill to settled cash, once and after the execution date. No real holiday or T+1 calendar is enforced yet.

Stock and Treasury purchases draw settled cash, reserving existing unsettled payables. Any new margin borrowing is only hypothetical, only on eligible margin accounts with explicit plan opt-in. Long put premiums consume cash; short option writing is not implemented. Margin repayment reduces settled cash and principal together and cannot silently create a replacement borrowing.

Every unique journal event triggers an independent ledger check: marked equity from holdings, settled cash and receivables less liabilities must equal opening equity plus fill-versus-mark changes and fees. A discrepancy halts processing.

Treasury collateral credit is **reported only**. It never becomes a new cash balance, and acquiring more Treasury face does not generate extra collateral credit without independent broker confirmation.

`SELL_OPTION` identifies an opening-ledger long call or put with `identifier`,
whole `contracts`, `limit_premium`, explicit `trading_permission: true` and an
approved total `fee`. Accounting uses the held contract's actual multiplier.
It rejects oversells, new contracts proposed in the same batch, expired contracts
and expiration-day sales. Closing a hedge retains the post-trade stress and
gross-budget veto; the word "close" does not establish risk reduction.

`SELL_TREASURY` uses an existing identifier, whole-dollar `face_value`,
`dirty_price_per_100` and total `fee`. The opening position must separately
declare `collateral.status: INELIGIBLE`, `source: broker` and
`encumbrance_status: UNENCUMBERED`. Ineligibility alone never proves that an
asset is free to sell. These remain unverified snapshot inputs in this offline
replay. An eligible, encumbered or unknown holding is blocked; the replay does
not invent collateral release or revised broker buying power. Treasury exits
must occur on the opening ledger's UTC date: the existing constant-face coupon
replayer cannot account for interim dated inventory changes. Later exits need a
fresh reconciled ledger that carries prior coupons and receivables.

Both exits support partial fills, price floors, cumulative fee caps, exact
inventory reductions, full zero-position removal, prefix recovery, duplicate
suppression and later settlement through the existing OMS. All new direct
FILL events now enforce elapsed account/mark/preview/market age, as MATCH does.
All events must occur at or after the ledger valuation. Settlement and lifecycle
cash flows may occur later without pretending that the original quote refreshed.
Identical execution retries remain idempotent after the quote expires. The
13-event fixture uses seconds after valuation so every new fill is within its
unchanged 60-second policy.

## Synthetic example outcome

The example replays 13 events. A QQQ sale is partially filled (4 shares plus 6 shares); then an existing US Treasury position is enlarged, one long protective put is acquired, and $2,000 of margin debt is repaid.

| Item | Replayed value |
|---|---:|
| Marked net liquidation | $123,945 |
| Settled cash | $3,706 |
| Unsettled receivables | $3,499 |
| Margin debt | $48,000 |
| Informational broker Treasury credit | $90,000 |
| Equity/option/Treasury order states | Four FILLED |
| Live order submission | Disabled |

All dollar amounts and events are invented; no broker has confirmed these orders.

## Remaining institution-level engineering work

This is not an authenticated, durable, production order-management system. It does not connect to IBKR, submit actual paper orders, track real-time buying power, enforce real settlement calendars, validate OCC/CUSIP identifiers, persist a signed append-only journal, handle real broker order IDs, or continuously re-risk partially filled baskets. Real brokers can fill orders during cancel requests or after a disconnect, so UNKNOWN_OUTCOME must trigger broker reconciliation before any retries.

The separate IBKR modules now provide read-only positions/order state,
What-If previews, a durable Paper journal and operator-confirmed cash-equity
Paper submission/reconciliation. This synthetic OMS does not inherit that
broker authority. Its post-fill risk checks and hash-chained event audit are
local numerical controls, not authenticated broker margin or order receipts.

## Dated execution policies in the existing OMS

An equity leg can now carry an `execution` object. Supported policy types are
`LIMIT`, `MARKET`, `STOP`, `STOP_LIMIT`, `TWAP`, `VWAP` and `BRACKET_EXIT`.
These are conservative **offline simulation policies**. They do not implement
or invoke IBKR's proprietary routing algorithms. Order semantics were checked
against the [IBKR order-type reference](https://www.interactivebrokers.com/en/trading/ordertypes.php).

The same approved `limit_price` remains an outer price-protection boundary for
all policies, including MARKET and STOP. Consequently a gap can prevent a fill;
the simulation never promises a guaranteed stop execution. STOP and STOP_LIMIT
latch on a dated last-trade crossing; both then respect the approved limit.
TWAP releases integer cumulative quotas at equal time intervals. VWAP uses a
provided, hashed volume profile available before the start, never the future
realized session volume. A maximum child size, incremental observed tape-volume
participation, displayed contra size, explicit fees and square-root impact
bound each child. The first in-window quote establishes the volume baseline.
Zero new volume does not create another fill. Resting queue fills are not
assumed. Slippage/impact are explicit uncalibrated simulation assumptions;
`fill_probability` is unavailable until a separately validated model exists.

`BRACKET_EXIT` controls the two alternative exits of an **already-held long
equity position**. A first partial fill selects one exit and cancels the other;
the remaining quantity stays with that selected exit. It is not the complete
three-order parent-entry/child-exit broker bracket. No short position, new
option capability or live order type is granted by this policy.

Every policy requires exactly `type`, `start_at`, `end_at`,
`max_child_quantity`, `participation_rate`,
`impact_bps_at_full_participation`, `fee_per_unit` and
`max_quote_age_seconds`. STOP/STOP_LIMIT add `stop_price`; BRACKET_EXIT adds
`stop_price` and `take_profit_price`; TWAP adds `slices`; VWAP adds `slices`,
`volume_profile`, `profile_available_at` and `profile_evidence_sha256`.
Windows are at most one day, schedules at most 1,000 slices/child fills, and
the existing journal remains bounded to 10,000 events.

A MATCH event supplies `quote` with `quote_id`, `identifier`, `observed_at`,
`bid`, `ask`, `bid_size`, `ask_size`, `last_price`, `cumulative_volume`,
`source: "synthetic"` and `source_evidence_sha256`. Evidence hashes are lineage
references, not proof of source authenticity. IDs are immutable across the
whole bounded replay. Identical retries cannot consume liquidity twice.
Execution policies for multiple legs of the same security are rejected until
an explicit shared-liquidity/netting coordinator exists.

Policy start, observations and fills cannot precede the ledger valuation.
Snapshot/quote ages accumulate with replay time; expired account, preview or
position-mark budgets block matching. A longer schedule requires a freshly
reviewed ledger/plan; it cannot silently refresh old snapshots. Quotes outside
the approved mark-deviation band are rejected. Pre-match and post-fill risk
value the traded long inventory at the observed bid, while reconciliation
retains the original accounting marks. Thus a more current risk valuation is
not misrepresented as a cash flow. Manual FILL events cannot bypass a policy.

Run the checked-in synthetic three-slice example without network access:

```sh
atlaspm oms-replay --ledger examples/institutional_batch_ledger.json --plan examples/paper_execution_plan.json --events examples/paper_execution_events.json --output local_data/paper_execution_report.json
```

This is the existing OMS CLI and ledger, not a second execution database.
The example sells ten invented shares in three slices and reconciles the
resulting receivable, fees and risk checks. Prefix replay and duplicate event
handling produce the same audit and accounting result after restart.

Never commit brokerage credentials or personal portfolio records to public GitHub.
