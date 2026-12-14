"""Bounded existing-factor Gateway export for independent training or replay review.

No factor values, security identities or vendor availability are fabricated.
The prepared panel remains unapproved until a separate training or backtest
review authorizes its exact bytes, configuration and evidence. Existing stores are read-only.
"""
from __future__ import annotations

from contextlib import closing
import csv
from datetime import UTC,datetime,timedelta
from fractions import Fraction
import io
import json
import os
from pathlib import Path

from atlaspm.data import factor_db,quality_review,unified,unified_pipeline
from atlaspm.data.hf_stock5m_certification_v5 import fingerprint
from atlaspm.data.sec_download import _atomic_write
from atlaspm.engine.contracts import finite,timestamp
from atlaspm.research.real_dataset_v6 import _calendar
from atlaspm.research.reviewed_training import _file,_fixture_source,_json,_panel,MAX_DATA_BYTES,MAX_EVIDENCE_BYTES,SID
from atlaspm.research.training_registry import FLAGS,canonical,digest

AVAILABILITY_FIELDS=("symbol","trade_date","observed_at","available_at","decision_at")


def _months(start,end):
    y,m=start.year,start.month
    result=[]
    while (y,m)<=(end.year,end.month):
        result.append(f"{y:04d}-{m:02d}")
        y,m=(y+1,1) if m==12 else (y,m+1)
    return result


def _availability(path,*,symbols,calendar,max_rows):
    raw,receipt=_file(path,MAX_EVIDENCE_BYTES)
    reader=csv.DictReader(io.StringIO(raw.decode("utf-8-sig")))
    if tuple(reader.fieldnames or ())!=AVAILABILITY_FIELDS:
        raise ValueError("REVIEWED_EXPORT_AVAILABILITY_COLUMNS")
    rows={}
    for row in reader:
        if len(rows)>=max_rows or set(row)!=set(AVAILABILITY_FIELDS):
            raise ValueError("REVIEWED_EXPORT_AVAILABILITY_BUDGET_OR_SCHEMA")
        key=(row["symbol"],row["trade_date"])
        if key in rows or key[0] not in symbols or key[1] not in calendar:
            raise ValueError("REVIEWED_EXPORT_AVAILABILITY_SCOPE_OR_DUPLICATE")
        observed=timestamp(row["observed_at"],"observed_at")
        available=timestamp(row["available_at"],"available_at")
        decision=timestamp(row["decision_at"],"decision_at")
        market_close=datetime.fromtimestamp(calendar[key[1]]/1000,UTC)
        if not market_close==observed<=available<=decision or decision.date().isoformat()!=key[1]:
            raise ValueError("REVIEWED_EXPORT_AVAILABILITY_LOOKAHEAD_OR_CLOSE_MISMATCH")
        rows[key]={k:row[k] for k in AVAILABILITY_FIELDS[2:]}
    if not rows:
        raise ValueError("REVIEWED_EXPORT_EMPTY_AVAILABILITY")
    return rows,receipt


def _sqlite_observations(start,end,symbols,max_rows,test_fixture):
    observed={}
    with closing(unified.iter_batches("equity_daily",start=start,end=end,symbols=symbols,
            columns=["adjusted_close"],purpose="exploratory",batch_size=512)) as batches:
        for batch in batches:
            for symbol,day,price,provider in batch.rows:
                key=(symbol,str(day))
                if key in observed or len(observed)>=max_rows:
                    raise ValueError("REVIEWED_EXPORT_SQLITE_SOURCE_BUDGET_OR_DUPLICATE")
                fixture=_fixture_source(provider)
                if fixture!=test_fixture:
                    raise ValueError("REVIEWED_EXPORT_FIXTURE_SOURCE_SCOPE_MISMATCH")
                observed[key]=(finite(float(price),"source_close",minimum=.000001),provider)
    return observed


def _check_identity_origin(member, test_fixture):
    if not test_fixture and any(_fixture_source(source[key]) for source in member["sources"]
                                for key in ("source_family", "source_url", "reviewer")):
        raise ValueError("REVIEWED_EXPORT_FIXTURE_IDENTITY_CANNOT_BE_REAL")


def _match_replay_actions(panel, snapshot, events, first, last):
    """Check the actual dated ledger again at export, including post-exit days."""
    day = snapshot["trade_date"]
    seen = set()
    for claim in snapshot["actions"]:
        if claim["security_id"] not in panel["sectors"] or not first <= claim["effective_date"] <= last:
            continue
        _check_identity_origin(claim, panel["synthetic_fixture"])
        event = events.get(claim["record_id"])
        if (not event or event["security_id"] != claim["security_id"]
                or event["effective_date"] != claim["effective_date"]):
            raise ValueError("REVIEWED_EXPORT_UNDECLARED_OR_CONFLICTING_ACTION")
        kind = event["kind"]
        expected = "CASH_EXIT" if kind == "CASH_MERGER" else kind
        if (claim["kind"] != expected
                or claim["known_date"] >= timestamp(event["available_at"], "action").astimezone(UTC).date().isoformat()
                or (kind == "SPLIT" and Fraction(claim["value"]) != Fraction(event["new_shares"], event["old_shares"]))
                or (kind in {"CASH_DIVIDEND", "CASH_MERGER"}
                    and Fraction(claim["value"]) != Fraction(str(event["cash_per_share"])))
                or (kind == "TICKER_CHANGE" and event["new_symbol"] != claim["new_symbol"])):
            raise ValueError("REVIEWED_EXPORT_ACTION_LEDGER_TERMS_OR_AVAILABILITY")
        seen.add(event["event_id"])
    for event in events.values():
        if event["kind"] == "LISTING":
            if day == event["effective_date"] and not any(
                    m["security_id"] == event["security_id"] and m["valid_from"] == day
                    and m["known_date"] < timestamp(event["available_at"], "listing").astimezone(UTC).date().isoformat()
                    for m in snapshot["members"]):
                raise ValueError("REVIEWED_EXPORT_LISTING_EVIDENCE")
        elif day >= event["effective_date"] and event["event_id"] not in seen:
            raise ValueError("REVIEWED_EXPORT_MISSING_OR_RETRACTED_ACTION")


def _add_execution_marks(panel, *, scope_path, lineage, calendar, identities, aggregates, memory, threads):
    """Bind the strict factor lineage to complete, witnessed regular-session bars."""
    from atlaspm.research import reviewed_backtest
    raw, receipt = _file(scope_path, MAX_EVIDENCE_BYTES)
    scope = _json(raw)
    first, last = min(calendar), max(calendar)
    mapping = identities[first]
    fields = {"start", "end", "data_origin", "factor_lineage_id", "symbol_to_security_id",
              "sectors", "universe_known_at", "price_adjustment", "volume_unit",
              "source_reference", "backtest_rights_reviewed"}
    if (not isinstance(scope, dict) or set(scope) - {"events"} != fields or scope["start"] != first or scope["end"] != last
            or scope["data_origin"] != panel["data_origin"] or scope["backtest_rights_reviewed"] is not True
            or scope["price_adjustment"] != "unadjusted" or scope["volume_unit"] != "shares"
            or not isinstance(scope["source_reference"], str) or not 8 <= len(scope["source_reference"].strip()) <= 1000):
        raise ValueError("REVIEWED_EXPORT_REPLAY_SCOPE_OR_PRICE_BASIS")
    if not panel["synthetic_fixture"] and _fixture_source(scope["source_reference"]):
        raise ValueError("REVIEWED_EXPORT_FIXTURE_PRICE_EVIDENCE_CANNOT_BE_REAL")
    if (scope["factor_lineage_id"] != lineage["evidence_id"] or any(
            month["window_policy"] != factor_db.STRICT_WINDOW_POLICY for month in lineage["months"])):
        raise ValueError("REVIEWED_EXPORT_STRICT_FACTOR_LINEAGE_REQUIRED")
    events = scope.get("events", [])
    # A raw cross-session price change is not an economic return through
    # a split or an alias change. Limit this path to same-session factors.
    if not isinstance(events, list) or (events and set(panel["feature_names"]) - {"intraday_return", "intraday_range"}):
        raise ValueError("REVIEWED_EXPORT_EVENT_SAFE_FACTORS_REQUIRED")
    symbols = {s for day in identities.values() for s in day}
    ids = {sid for day in identities.values() for sid in day.values()}
    if (mapping != scope["symbol_to_security_id"] or (not events and any(row != mapping for row in identities.values()))
            or not isinstance(scope["sectors"], dict) or set(scope["sectors"]) != ids):
        raise ValueError("REVIEWED_EXPORT_REPLAY_IDENTITY_MISMATCH")
    known = timestamp(scope["universe_known_at"], "universe_known_at").astimezone(UTC)
    if known >= datetime.fromtimestamp(calendar[first][0]/1000, UTC):
        raise ValueError("REVIEWED_EXPORT_UNIVERSE_NOT_PRIOR_KNOWN")
    # Ledger evidence has date precision only. Do not use same-day claims
    # to justify an intraday universe cutoff.
    if known.year < 2:
        raise ValueError("REVIEWED_EXPORT_PRIOR_IDENTITY_EVIDENCE_REQUIRED")
    prior = (known.date() - timedelta(days=1)).isoformat()
    snapshot = unified.review_security(as_of=prior)
    if (snapshot["unresolved"] or
            {m["symbol"]: m["security_id"] for m in snapshot["members"] if m["symbol"] in mapping} != mapping):
        raise ValueError("REVIEWED_EXPORT_PRIOR_IDENTITY_EVIDENCE_REQUIRED")
    for member in snapshot["members"]:
        if member["symbol"] in mapping:
            _check_identity_origin(member, panel["synthetic_fixture"])
    reconciled = []
    for month in lineage["months"]:
        check = factor_db.reconcile_values(month["month"], memory=memory, threads=threads)
        if check["status"] != "FACTOR_VALUES_RECONCILED":
            raise ValueError("REVIEWED_EXPORT_FACTOR_RECOMPUTE_MISMATCH")
        reconciled.append(check)
    rows = {}
    for session in panel["sessions"]:
        day = session["date"]
        start_ms, _ = calendar[day]
        session["open_at"] = datetime.fromtimestamp(start_ms/1000, UTC).isoformat()
        names = {sid: symbol for symbol, sid in identities[day].items()}
        for asset in session["assets"]:
            if events:
                asset["symbol"] = names[asset["security_id"]]
            rows[day, asset["security_id"]] = asset
    # One counter per symbol/session. Never retain every 5m observation.
    cursor = {}
    bar_count = 0
    cutoff = datetime.fromtimestamp(calendar[last][1]/1000, UTC).isoformat()
    with closing(unified.iter_batches("equity_5m", start=first, end=last, as_of=cutoff,
            symbols=sorted(symbols), purpose="exploratory", batch_size=512, memory=memory, threads=threads)) as batches:
        for batch in batches:
            for symbol, trade_date, stamp, opening, high, low, close, volume, count, unique, bar_end in batch.rows:
                day = str(trade_date)
                key = (day, identities.get(day, {}).get(symbol))
                if key not in rows or type(stamp) is not int or stamp != cursor.get(key, calendar[day][0]):
                    raise ValueError("REVIEWED_EXPORT_MISSING_OR_UNEXPECTED_BAR")
                if count != 5 or unique != 5 or bar_end != stamp + 300000 or bar_end > calendar[day][1]:
                    raise ValueError("REVIEWED_EXPORT_PARTIAL_FIVE_MINUTE_BAR")
                if (not low <= min(opening, close) <= max(opening, close) <= high
                        or not unified._finite_numeric(volume) or not 0 <= volume < 2**53 or int(volume) != volume):
                    raise ValueError("REVIEWED_EXPORT_BAR_RANGE_OR_SHARE_VOLUME")
                if volume == 0 and (key not in cursor or bar_end == calendar[day][1]):
                    raise ValueError("REVIEWED_EXPORT_ZERO_VOLUME_EXECUTION_MARK")
                asset = rows[key]
                if key not in cursor:
                    asset.update(open=float(opening), volume=0)
                asset["volume"] += int(volume)
                if asset["volume"] >= 2**53:
                    raise ValueError("REVIEWED_EXPORT_SHARE_VOLUME_OVERFLOW")
                if bar_end == calendar[day][1] and float(close) != asset["close"]:
                    raise ValueError("REVIEWED_EXPORT_CLOSING_MARK_MISMATCH")
                cursor[key] = bar_end
                bar_count += 1
    if any(cursor.get(key) != calendar[key[0]][1] for key in rows):
        raise ValueError("REVIEWED_EXPORT_INCOMPLETE_SESSION")
    for key, asset in rows.items():
        start_ms, end_ms = calendar[key[0]]
        slots = (end_ms-start_ms)//300000
        if aggregates[key] != (asset["volume"], slots, 5*slots, end_ms-300000):
            raise ValueError("REVIEWED_EXPORT_FACTOR_BAR_AGGREGATE_MISMATCH")
    panel.update(mode="reviewed_backtest", universe_known_at=scope["universe_known_at"],
                 sectors=scope["sectors"], price_adjustment=scope["price_adjustment"])
    if events:
        panel["events"] = events
    reviewed_backtest._dataset(panel, {"score_feature": panel["feature_names"][0], "top_k": 1})
    return {"status": "BACKTEST_PANEL_PREPARED_APPROVAL_REQUIRED", "backtest_scope_receipt": receipt,
            "prior_identity_snapshot_sha256": digest(snapshot), "prior_identity_date": prior,
            "factor_reconciliation": reconciled, "regular_session_bars": bar_count,
            "bar_partitions": {m["month"]: m["content"]["bars"] for m in lineage["months"]},
            "execution_price_basis": "operator_attested_unadjusted_pending_independent_review",
            "volume_basis": "sum_of_completed_five_minute_share_volumes",
            "formal_backtest_authorized": False}


def export_gateway_panel(*,source,start,end,symbols,features,availability_csv,output,
                         max_rows=25000,memory="256MB",threads=1,test_fixture=False,backtest_scope=None):
    """Project selected existing factors and join exact historical evidence.

    Availability receipt values must describe the actual maximum availability
    of all source inputs used for each feature row. The exporter verifies their
    ordering and exact coverage; a reviewer verifies authenticity and meaning.
    It never substitutes session close for unknown vendor publication timing.
    """
    first,last=unified._day(start),unified._day(end)
    if source not in {"hf","sqlite"} or last<first or (last-first).days>366:
        raise ValueError("REVIEWED_EXPORT_SOURCE_OR_DATE_RANGE")
    if (not isinstance(symbols,list) or not 1<=len(symbols)<=128 or len(set(symbols))!=len(symbols)
        or any(not isinstance(s,str) or not unified.security_master.SYMBOL.fullmatch(s) for s in symbols)
        or not isinstance(features,list) or not 1<=len(features)<=16 or len(set(features))!=len(features)
        or any(f not in factor_db.FEATURES for f in features)):
        raise ValueError("REVIEWED_EXPORT_SYMBOL_OR_FEATURE_SCOPE")
    if type(max_rows) is not int or not 1<=max_rows<=50000 or type(test_fixture) is not bool:
        raise ValueError("REVIEWED_EXPORT_ROW_BUDGET")
    if type(threads) is not int or not 1<=threads<=4:
        raise ValueError("REVIEWED_EXPORT_THREAD_BUDGET")
    requested=Path(output).expanduser().absolute()
    if any(p.is_symlink() for p in (requested,*requested.parents)) or requested.with_suffix(".lineage.json").is_symlink():
        raise ValueError("REVIEWED_EXPORT_OUTPUT_SYMLINK_DENIED")
    target=unified.private_path(requested)
    if target.suffix!=".json" or (Path.cwd()/"local_data").is_symlink():
        raise ValueError("REVIEWED_EXPORT_PRIVATE_JSON_REQUIRED")
    months=_months(first,last)
    hours={d:(o,c) for d,o,c in _calendar(months) if start<=d<=end}
    calendar={d:c for d,(_,c) in hours.items()}
    if backtest_scope is not None and (source!="hf" or not 2<=len(symbols)<=20
            or not 2<=len(calendar)<=260 or len(calendar)*len(symbols)>max_rows):
        raise ValueError("REVIEWED_EXPORT_HF_FIXED_UNIVERSE_AND_SESSION_BUDGET")
    if not calendar:
        raise ValueError("REVIEWED_EXPORT_NO_TRADING_SESSIONS")
    receipts,availability=_availability(availability_csv,symbols=set(symbols),calendar=calendar,max_rows=max_rows)
    dataset="factors_"+source
    spec=unified.CATALOG[dataset]
    paths=list(unified._partitions(spec,first,last))
    sources=[]
    conventions=set()
    for path in paths:
        meta_path=path.with_suffix(".json")
        meta=factor_db._read_meta(meta_path)
        month=path.stem[-7:]
        if (not meta or (meta.get("version"),meta.get("month"),meta.get("source"),meta.get("session"))
            !=(factor_db.VERSION,month,source,"rth")):
            raise ValueError("REVIEWED_EXPORT_FACTOR_MANIFEST_MISMATCH")
        sources.extend([fingerprint(path),fingerprint(meta_path)])
        convention=meta.get("source_price_adjustment","UNSPECIFIED")
        if not isinstance(convention,str):
            raise ValueError("REVIEWED_EXPORT_PRICE_CONVENTION_REQUIRED")
        conventions.add(convention)
    if len(conventions)!=1 or "UNSPECIFIED" in conventions:
        raise ValueError("REVIEWED_EXPORT_PRICE_CONVENTION_REQUIRED")
    if backtest_scope is not None and conventions!={"UNVERIFIED_HF_RAW"}:
        raise ValueError("REVIEWED_EXPORT_CONFLICTING_PRICE_CONVENTION")
    lineage=None
    if source=="hf":
        lineage=unified_pipeline.factor_preflight(months[0],months[-1],memory=memory,threads=threads)
        if not lineage["structural_preflight_passed"]:
            raise ValueError("REVIEWED_EXPORT_FACTOR_LINEAGE_BLOCKED")
    sqlite_rows=_sqlite_observations(start,end,symbols,max_rows,test_fixture) if source=="sqlite" else None
    before=quality_review._ledger_digest()
    snapshots={}
    identities={}
    for day in calendar:
        snap=unified.review_security(as_of=day,trade_date=day)
        if len(snap["members"])>50000:
            raise ValueError("REVIEWED_EXPORT_IDENTITY_SNAPSHOT_BUDGET")
        if snap["unresolved"]:
            raise ValueError("REVIEWED_EXPORT_UNRESOLVED_IDENTITY_CLAIMS")
        mapping={}
        for member in snap["members"]:
            symbol,sid=member["symbol"],member["security_id"]
            if symbol in symbols:
                if symbol in mapping or not SID.fullmatch(sid):
                    raise ValueError("REVIEWED_EXPORT_AMBIGUOUS_OR_UNTYPED_IDENTITY")
                _check_identity_origin(member,test_fixture)
                mapping[symbol]=sid
        if len(set(mapping.values()))!=len(mapping):
            raise ValueError("REVIEWED_EXPORT_DUPLICATE_SECURITY_IDENTITY")
        if backtest_scope is None and any(a["security_id"] in mapping.values() and start<=a["effective_date"]<=end for a in snap["actions"]):
            raise ValueError("REVIEWED_EXPORT_CORPORATE_ACTION_REQUIRES_ADJUSTED_SOURCE_REVIEW")
        identities[day]=mapping
        snapshots[day]=digest(snap)
    provider="deterministic_test_fixture" if test_fixture else "factor_"+source
    sessions={}
    used=set()
    aggregates={}
    fields=("volume_shares","observed_5m_bars","observed_1m_bars","last_observed_bar_ms") if backtest_scope is not None else ()
    with closing(unified.iter_batches(dataset,start=start,end=end,columns=["close",*features,*fields],
            symbols=symbols,purpose="exploratory",batch_size=512,memory=memory,threads=threads)) as batches:
        for batch in batches:
            for values in batch.rows:
                if len(used)>=max_rows:
                    raise ValueError("REVIEWED_EXPORT_ROW_LIMIT")
                row=dict(zip(batch.columns,values,strict=True))
                day=str(row["trade_date"])
                symbol=row["symbol"]
                key=(symbol,day)
                if key in used or key not in receipts or day not in calendar:
                    raise ValueError("REVIEWED_EXPORT_MISSING_AVAILABILITY_OR_DUPLICATE")
                sid=identities[day].get(symbol)
                if sid is None:
                    raise ValueError("REVIEWED_EXPORT_MISSING_PRIOR_KNOWN_IDENTITY")
                if sqlite_rows is not None and (key not in sqlite_rows or float(row["close"])!=sqlite_rows[key][0]):
                    raise ValueError("REVIEWED_EXPORT_FACTOR_SOURCE_PRICE_MISMATCH")
                if fields:
                    aggregates[day,sid]=tuple(row[f] for f in fields)
                receipt=receipts[key]
                if any(not unified._finite_numeric(row[f]) for f in features):
                    raise ValueError("REVIEWED_EXPORT_INCOMPLETE_OR_NONNUMERIC_FACTOR")
                sample={"security_id":sid,"source":provider,"observed_at":receipt["observed_at"],
                    "available_at":receipt["available_at"],"close":finite(float(row["close"]),"close",minimum=.000001),
                    "features":{f:finite(float(row[f]),f) for f in features}}
                session=sessions.setdefault(day,{"date":day,"close_at":receipt["decision_at"],"assets":[]})
                if timestamp(session["close_at"],"decision_at")!=timestamp(receipt["decision_at"],"decision_at"):
                    raise ValueError("REVIEWED_EXPORT_INCONSISTENT_DECISION_CUTOFF")
                session["assets"].append(sample)
                used.add(key)
    if sqlite_rows is not None and (set(sqlite_rows)!=used or _sqlite_observations(start,end,symbols,max_rows,test_fixture)!=sqlite_rows):
        raise ValueError("REVIEWED_EXPORT_SQLITE_SOURCE_CHANGED_OR_COVERAGE")
    if used!=set(receipts) or set(sessions)!=set(calendar):
        raise ValueError("REVIEWED_EXPORT_RECEIPT_OR_SESSION_COVERAGE_MISMATCH")
    for day,session in sessions.items():
        session["assets"].sort(key=lambda r:r["security_id"])
        if len({a["security_id"] for a in session["assets"]})!=len(session["assets"]):
            raise ValueError("REVIEWED_EXPORT_DUPLICATE_SESSION_IDENTITY")
    panel={"mode":"reviewed","synthetic_fixture":test_fixture,
           "data_origin":"deterministic_test_fixture" if test_fixture else "external_data",
           "providers":[provider],"feature_names":features,"sessions":[sessions[d] for d in sorted(sessions)]}
    _panel(panel)
    extension={}
    if backtest_scope is not None:
        if (used != {(symbol, day) for day, mapping in identities.items() for symbol in mapping}
                or {symbol for symbol, _ in used} != set(symbols)):
            raise ValueError("REVIEWED_EXPORT_FIXED_UNIVERSE_COVERAGE_OR_EVENT_MISMATCH")
        extension=_add_execution_marks(panel,scope_path=backtest_scope,lineage=lineage,calendar=hours,
                                       identities=identities,aggregates=aggregates,memory=memory,threads=threads)
    if quality_review._ledger_digest() != before:
        raise ValueError("REVIEWED_EXPORT_IDENTITY_EVIDENCE_CHANGED")
    events = {e["event_id"]: e for e in panel.get("events", [])}
    for day, sha in snapshots.items():
        current = unified.review_security(as_of=day, trade_date=day)
        if digest(current) != sha:
            raise ValueError("REVIEWED_EXPORT_IDENTITY_EVIDENCE_CHANGED")
        if backtest_scope is not None:
            _match_replay_actions(panel, current, events, start, end)
    if events:
        extension.update(event_count=len(events), events_sha256=digest(panel["events"]),
                         inactive_symbol_sessions=len(symbols)*len(calendar)-len(used))
    if any(fingerprint(Path(item["path"]))!=item for item in sources) or _file(availability_csv,MAX_EVIDENCE_BYTES)[1]!=availability:
        raise ValueError("REVIEWED_EXPORT_SOURCE_CHANGED")
    if lineage is not None:
        current=unified_pipeline.factor_preflight(months[0],months[-1],memory=memory,threads=threads)
        if current["evidence_id"]!=lineage["evidence_id"] or not current["structural_preflight_passed"]:
            raise ValueError("REVIEWED_EXPORT_LINEAGE_CHANGED")
    if backtest_scope is not None:
        if _file(backtest_scope,MAX_EVIDENCE_BYTES)[1]!=extension["backtest_scope_receipt"]:
            raise ValueError("REVIEWED_EXPORT_REPLAY_SCOPE_CHANGED")
        if digest(unified.review_security(as_of=extension["prior_identity_date"]))!=extension["prior_identity_snapshot_sha256"]:
            raise ValueError("REVIEWED_EXPORT_PRIOR_IDENTITY_EVIDENCE_CHANGED")
    raw=canonical(panel).encode("utf-8")
    if len(raw)>MAX_DATA_BYTES:
        raise ValueError("REVIEWED_EXPORT_OUTPUT_BYTE_LIMIT")
    report={**FLAGS,"status":"REVIEWED_PANEL_PREPARED_APPROVAL_REQUIRED","dataset":dataset,"start":start,"end":end,
        "rows":len(used),"sessions":len(sessions),"features":features,"symbols":symbols,
        "data_origin":panel["data_origin"],"dataset_sha256":digest(panel),"output":str(target),
        "source_partitions":sources,"source_price_adjustment":next(iter(conventions)),
        "sqlite_source_provider_tags":sorted({v[1] for v in sqlite_rows.values()}) if sqlite_rows is not None else None,
        "sqlite_observations_sha256":digest([[*key,*value] for key,value in sorted(sqlite_rows.items())]) if sqlite_rows is not None else None,
        "availability_receipt":availability,"identity_ledger_sha256":before,
        "identity_snapshots_sha256":digest(snapshots),"factor_lineage_id":lineage["evidence_id"] if lineage else None,
        "missing_selected_symbol_sessions":0 if events else len(symbols)*len(calendar)-len(used),
        "point_in_time_verified":False,"approved_for_backtest":False,"training_data_authorized":False,
        "source_authenticity_verified_by_software":False,
        "availability_basis":"operator_supplied_actual_maximum_input_availability_receipt",
        "approval_required":"six evidence categories plus exact dataset/configuration signature"}
    report.update(extension)
    report_raw=canonical(report).encode("utf-8")
    sidecar=target.with_suffix(".lineage.json")
    target.parent.mkdir(parents=True,exist_ok=True)
    lock=target.with_suffix(".export.lock")
    fd=os.open(lock,os.O_CREAT|os.O_EXCL|os.O_WRONLY,0o600)
    os.close(fd)
    try:
        for file,body in ((target,raw),(sidecar,report_raw)):
            if file.exists():
                if file.is_symlink() or not file.is_file() or file.stat().st_size!=len(body) or file.read_bytes()!=body:
                    raise ValueError("REVIEWED_EXPORT_REFUSES_OVERWRITE")
        for file,body in ((target,raw),(sidecar,report_raw)):
            if not file.exists():
                _atomic_write(file,lambda handle,content=body: handle.write(content))
    finally:
        lock.unlink(missing_ok=True)
    return report


def main():
    import argparse
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--source",choices=("hf","sqlite"),required=True)
    p.add_argument("--start",required=True)
    p.add_argument("--end",required=True)
    p.add_argument("--symbols",nargs="+",required=True)
    p.add_argument("--features",nargs="+",required=True)
    p.add_argument("--availability-csv",required=True,type=Path)
    p.add_argument("--backtest-scope",type=Path,help="Prepare a replay panel using independent HF price-basis evidence")
    p.add_argument("--output",required=True,type=Path)
    p.add_argument("--max-rows",type=int,default=25000)
    p.add_argument("--memory",default="256MB")
    p.add_argument("--threads",type=int,default=1)
    p.add_argument("--test-fixture",action="store_true")
    args=vars(p.parse_args())
    print(json.dumps(export_gateway_panel(**args),indent=2,allow_nan=False))


if __name__=="__main__":
    main()
