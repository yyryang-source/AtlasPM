"""Explicit hash-bound submission to the existing single alpha inbox worker.

No local model call, alternative decision engine or numeric prediction.
Nonfixture equity identity must be corroborated by the existing dated ledger;
that ledger still does not independently certify source authenticity.
"""
from contextlib import closing, ExitStack
from datetime import UTC, datetime
import json
from pathlib import Path
import re
import sqlite3

from atlaspm.data import unified, quality_review
from atlaspm.data.api_gateway import _strict_json
from atlaspm.data.market_db import DB_PATH, private_path
from atlaspm.data.microstructure import FLAGS, time_us, iso_us
from atlaspm.data.provider_policy import local_rights
from atlaspm.data import hf_stock5m_security_master_v53 as master
from atlaspm.research import alpha_inbox
from atlaspm.research.financial_events import _digest
from atlaspm.research.training_registry import digest

SCHEMA = "atlaspm_central_liquidity_observation_v1"


def identity_binding(*, symbol, security_id, as_of):
    if not isinstance(symbol, str) or not re.fullmatch(r"[A-Z][A-Z0-9.\-]{0,15}", symbol):
        raise ValueError("LIQUIDITY_INVALID_CENTRAL_SYMBOL")
    if not isinstance(security_id, str) or not re.fullmatch(r"conid:[1-9][0-9]{0,18}", security_id):
        raise ValueError("LIQUIDITY_CONID_IDENTITY_REQUIRED")
    day = iso_us(time_us(as_of))[:10]
    path = private_path(master.BASE / "ledger.sqlite3", exists=True)
    # Bound the existing snapshot resolver's materialized input and source scan.
    with closing(sqlite3.connect(path.as_uri()+"?mode=ro", uri=True)) as con:
        rows = con.execute("SELECT claim_json FROM claims LIMIT 5001").fetchall()
    if len(rows) > 5000 or sum(len(row[0].encode()) for row in rows) > 16*1024**2:
        raise ValueError("LIQUIDITY_IDENTITY_LEDGER_BUDGET")
    files = set()
    for (raw,) in rows:
        row = _strict_json(raw)
        files.add(private_path(Path(row["evidence_path"]), exists=True))
    if len(files) > 128 or sum(path.stat().st_size for path in files) > 64*1024**2:
        raise ValueError("LIQUIDITY_IDENTITY_SOURCE_BUDGET")
    before = quality_review._ledger_digest()
    snapshot = unified.review_security(as_of=day, trade_date=day)
    if quality_review._ledger_digest() != before:
        raise ValueError("LIQUIDITY_IDENTITY_CHANGED_DURING_REVIEW")
    matches = [row for row in snapshot["members"] if row["symbol"] == symbol or row["security_id"] == security_id]
    if (snapshot["unresolved"] or len(matches) != 1 or matches[0]["symbol"] != symbol
            or matches[0]["security_id"] != security_id):
        raise ValueError("LIQUIDITY_DATED_IDENTITY_MISSING_OR_CONFLICTING")
    member = matches[0]
    proof = {"symbol": symbol, "security_id": security_id, "as_of_date": day,
             "record_id": member["record_id"], "known_date": member["known_date"],
             "valid_from": member["valid_from"], "valid_to": member["valid_to"],
             "exchange": member["exchange"], "sources": [
                 {key: source[key] for key in ("source_family", "evidence_sha256", "known_date")}
                 for source in member["sources"]], "ledger_sha256": before,
             "source_authenticity_verified": False}
    return {**proof, "binding_sha256": digest(proof)}


def _eligible(report, *, now):
    if (report["status"] != "DESCRIPTIVE_LIQUIDITY_REVIEW" or report["page_rows"] < 1
            or report["has_more"] or report["quality_counts"] or report["synthetic_fixture"]
            or report["identity_binding"] is None or report["asset_type"] not in {"stock", "etf"}):
        raise ValueError("LIQUIDITY_SUBMISSION_REQUIRES_COMPLETE_CLEAN_NONFIXTURE_EQUITY_PAGE")
    cutoff = time_us(report["as_of"])
    if cutoff > now:
        raise ValueError("LIQUIDITY_SUBMISSION_FUTURE_CUTOFF")
    age_limit = report["query"]["max_age_seconds"]
    if report["query"]["dataset"] == "depth_events":
        book = report["book_metrics"]
        if book is None:
            raise ValueError("LIQUIDITY_SUBMISSION_FRESH_BOOK_REQUIRED")
        origin = cutoff-round(book["quote_receipt_age_seconds"]*1000000)
    else:
        if not report["trade_metrics"]["observed_trade_count"] or report["oldest_trade_received_at"] is None:
            raise ValueError("LIQUIDITY_SUBMISSION_FRESH_TRADES_REQUIRED")
        origin = time_us(report["oldest_trade_received_at"])
    expires = origin+age_limit*1000000
    if not origin <= cutoff <= now < expires:
        raise ValueError("LIQUIDITY_SUBMISSION_EXPIRED_OBSERVATION")
    return expires


def _observation(report, *, database, expires):
    relative = database.relative_to((Path.cwd()/"local_data").resolve())
    return {**FLAGS, "schema": SCHEMA,
        "descriptive_only": True, "security_id": report["security_id"], "conid": report["conid"],
        "symbol": report["symbol"], "asset_type": report["asset_type"], "observation_sha256": report["report_sha256"],
        "observation_as_of": report["as_of"], "expires_at": iso_us(expires),
        "market_database": (Path("local_data")/relative).as_posix(),
        "stream_id": report["stream_id"], "query": report["query"], "next_after_id": report["next_after_id"],
        "identity_binding": report["identity_binding"], "input_sha256": report["input_sha256"],
        "book_metrics": report["book_metrics"], "trade_metrics": report["trade_metrics"],
        "expected_return": None, "direction": None, "coverage_verified": False,
        "data_origin": report["data_origin"], "research_id": report["research_contract"]["research_id"]}


def _identity_current(report, *, now):
    current = identity_binding(symbol=report["symbol"], security_id=report["security_id"], as_of=iso_us(now))
    # Date-specific validity is checked again if processing crosses midnight.
    return all(current[key] == value for key, value in report["identity_binding"].items()
               if key not in {"as_of_date", "binding_sha256"})


def observation_current(row, *, as_of):
    """Recheck this schema immediately before existing Central AI consumption.

    Other evidence keeps its existing policy. Only the already bounded selected
    context is checked, so at most 24 retained captures are reconstructed. No
    network, new storage, or inference is involved. Historical context arguments
    cannot revive an observation that has expired or changed in the meantime.
    """
    if row["provider"] != "ibkr":
        return True
    try:
        observation = _strict_json(row["text"])
    except (ValueError, TypeError):
        return True  # Ordinary provider prose is not this structured route.
    if not isinstance(observation, dict) or observation.get("schema") != SCHEMA:
        return True
    try:
        from atlaspm.research.liquidity_research import review
        database = private_path(Path(observation["market_database"]), exists=True)
        now = max(time_us(as_of), time_us(datetime.now(UTC).isoformat()))
        report = review(stream_id=observation["stream_id"], as_of=observation["observation_as_of"],
                        symbol=observation["symbol"], database=database, **observation["query"])
        expires = _eligible(report, now=now)
        if digest(observation) != digest(_observation(report, database=database, expires=expires)):
            return False
        if row["symbols"] != [report["symbol"]] or not time_us(row["received_at"]) <= now < time_us(row["expires_at"]) <= expires:
            return False
        newer = unified.read_microstructure(report["query"]["dataset"], stream_id=report["stream_id"],
            as_of=iso_us(now), after_id=report["next_after_id"], limit=1, database=database, include_book=False)
        if newer["events"]:
            return False
        return _identity_current(report, now=now)
    except (ValueError, TypeError, KeyError, OSError, sqlite3.Error):
        return False


def submit(*, dataset, stream_id, as_of, symbol, security_id, expected_sha256,
           after_id=0, limit=1000, database=DB_PATH, max_age_seconds=60,
           inbox_path=alpha_inbox.PATH):
    """Recompute reviewed bytes, then enqueue once; never run inference here."""
    from atlaspm.research.liquidity_research import review
    if not isinstance(expected_sha256, str) or not re.fullmatch(r"[0-9a-f]{64}", expected_sha256):
        raise ValueError("LIQUIDITY_REVIEWED_REPORT_HASH_REQUIRED")
    database = private_path(Path(database), exists=True)
    ledger = private_path(master.BASE / "ledger.sqlite3", exists=True)
    inbox = private_path(Path(inbox_path))
    if inbox in {database, ledger}:
        raise ValueError("LIQUIDITY_INBOX_MUST_USE_EXISTING_SEPARATE_INBOX_STORE")
    # Short reservations prevent a concurrent delivery or claim retraction from
    # superseding the verified observation between final check and inbox commit.
    # No market or identity rows are written by this operation.
    with ExitStack() as stack:
        for path in (database, ledger):
            con = stack.enter_context(closing(sqlite3.connect(path, timeout=5)))
            con.execute("BEGIN IMMEDIATE")
        report = review(dataset=dataset, stream_id=stream_id, as_of=as_of, after_id=after_id,
                        limit=limit, database=database, max_age_seconds=max_age_seconds, symbol=symbol)
        if report["report_sha256"] != expected_sha256:
            raise ValueError("LIQUIDITY_REVIEWED_REPORT_HASH_MISMATCH")
        if report["security_id"] != security_id or security_id != "conid:"+str(report["conid"]):
            raise ValueError("LIQUIDITY_SUBMISSION_IDENTITY_MISMATCH")
        now = datetime.now(UTC)
        expires = _eligible(report, now=time_us(now.isoformat()))
        newer = unified.read_microstructure(dataset, stream_id=stream_id, as_of=now.isoformat(),
                    after_id=report["next_after_id"], limit=1, database=database, include_book=False)
        if newer["events"]:
            raise ValueError("LIQUIDITY_SUBMISSION_OBSERVATION_SUPERSEDED")
        # Identity evidence files are outside SQLite; rehash them immediately
        # before passing the observation to the existing rights-gated writer.
        if identity_binding(symbol=symbol, security_id=security_id, as_of=as_of) != report["identity_binding"]:
            raise ValueError("LIQUIDITY_SUBMISSION_IDENTITY_CHANGED")
        local_rights("ibkr", retention=True)
        now = datetime.now(UTC)
        if not _identity_current(report, now=time_us(now.isoformat())):
            raise ValueError("LIQUIDITY_SUBMISSION_IDENTITY_CHANGED")
        expires = min(expires, _eligible(report, now=time_us(now.isoformat())))
        ttl = (expires-time_us(now.isoformat()))//1000000
        if ttl < 1:
            raise ValueError("LIQUIDITY_SUBMISSION_TOO_CLOSE_TO_EXPIRY")
        observation = _observation(report, database=database, expires=expires)
        # Advancing a cutoff or relaxing a freshness budget must not renew the
        # same retained observation in the AI inbox.
        revision = "liquidity:"+digest([security_id, symbol, stream_id, dataset,
            after_id, report["next_after_id"], report["input_sha256"]])
        inserted = alpha_inbox.ingest(provider="ibkr", text=json.dumps(observation, sort_keys=True, allow_nan=False),
            symbols=[symbol], received_at=now.isoformat(), ttl=ttl,
            path=inbox, source_revision=revision)
        with closing(alpha_inbox.connect(inbox)) as con:
            row = con.execute("""SELECT e.id,e.body FROM source_seen s JOIN evidence e ON e.id=s.evidence_id
                WHERE s.id=?""", (_digest(["ibkr", revision]),)).fetchone()
        if row is None:
            raise ValueError("LIQUIDITY_INBOX_RECEIPT_MISSING")
        evidence = _strict_json(row[1])
        if (evidence["evidence_id"] != row[0] or evidence["evidence_id"] != _digest(
                {key: value for key, value in evidence.items() if key != "evidence_id"})):
            raise ValueError("LIQUIDITY_INBOX_RECEIPT_DIGEST_MISMATCH")
        stored = _strict_json(evidence["text"])
        if (stored.get("schema") != SCHEMA or evidence["provider"] != "ibkr" or evidence["symbols"] != [symbol]
                or any(stored.get(key) != observation[key] for key in
                       ("security_id", "symbol", "stream_id", "next_after_id", "input_sha256"))):
            raise ValueError("LIQUIDITY_INBOX_RECEIPT_SCOPE_MISMATCH")
    current = time_us(evidence["expires_at"]) > time_us(datetime.now(UTC).isoformat())
    return {**FLAGS, "status": "LIQUIDITY_OBSERVATION_SUBMITTED" if inserted else "LIQUIDITY_OBSERVATION_ALREADY_SUBMITTED",
            "evidence_id": evidence["evidence_id"], "observation_sha256": stored["observation_sha256"],
            "security_id": security_id, "symbol": symbol, "received_at": evidence["received_at"],
            "expires_at": evidence["expires_at"], "inbox_rows_inserted": inserted,
            "inbox_evidence_current": current,
            "central_decision_status": "PENDING_EXISTING_ALPHA_INBOX_WORKER" if current else "EXPIRED_WITHOUT_RENEWAL",
            "inference_invoked": False}
