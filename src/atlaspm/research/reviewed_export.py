"""Bounded existing-factor Gateway export for an explicit training-data review.

No factor values, security identities or vendor availability are fabricated.
The prepared panel remains unapproved until reviewed_training authorizes its
exact bytes, configuration and evidence. Existing stores are read-only.
"""
from __future__ import annotations

from contextlib import closing
import csv
from datetime import UTC,datetime
import io
import json
import os
from pathlib import Path

from atlaspm.data import factor_db,quality_review,unified,unified_pipeline
from atlaspm.data.hf_stock5m_certification_v5 import fingerprint
from atlaspm.data.sec_download import _atomic_write
from atlaspm.engine.contracts import finite,timestamp
from atlaspm.research.real_dataset_v6 import _calendar
from atlaspm.research.reviewed_training import _file,_panel,MAX_DATA_BYTES,MAX_EVIDENCE_BYTES,SID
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
                fixture=any(token in provider.lower() for token in ("synthetic","fixture"))
                if fixture!=test_fixture:
                    raise ValueError("REVIEWED_EXPORT_FIXTURE_SOURCE_SCOPE_MISMATCH")
                observed[key]=(finite(float(price),"source_close",minimum=.000001),provider)
    return observed


def export_gateway_panel(*,source,start,end,symbols,features,availability_csv,output,
                         max_rows=25000,memory="256MB",threads=1,test_fixture=False):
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
    target=unified.private_path(Path(output))
    if target.suffix!=".json" or (Path.cwd()/"local_data").is_symlink():
        raise ValueError("REVIEWED_EXPORT_PRIVATE_JSON_REQUIRED")
    months=_months(first,last)
    calendar={d:c for d,_,c in _calendar(months) if start<=d<=end}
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
                mapping[symbol]=sid
        if len(set(mapping.values()))!=len(mapping):
            raise ValueError("REVIEWED_EXPORT_DUPLICATE_SECURITY_IDENTITY")
        if any(a["security_id"] in mapping.values() and start<=a["effective_date"]<=end for a in snap["actions"]):
            raise ValueError("REVIEWED_EXPORT_CORPORATE_ACTION_REQUIRES_ADJUSTED_SOURCE_REVIEW")
        identities[day]=mapping
        snapshots[day]=digest(snap)
    provider="deterministic_test_fixture" if test_fixture else "factor_"+source
    sessions={}
    used=set()
    with closing(unified.iter_batches(dataset,start=start,end=end,columns=["close",*features],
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
    if (quality_review._ledger_digest()!=before or
        any(digest(unified.review_security(as_of=day,trade_date=day))!=sha for day,sha in snapshots.items())):
        raise ValueError("REVIEWED_EXPORT_IDENTITY_EVIDENCE_CHANGED")
    if any(fingerprint(Path(item["path"]))!=item for item in sources) or _file(availability_csv,MAX_EVIDENCE_BYTES)[1]!=availability:
        raise ValueError("REVIEWED_EXPORT_SOURCE_CHANGED")
    if lineage is not None:
        current=unified_pipeline.factor_preflight(months[0],months[-1],memory=memory,threads=threads)
        if current["evidence_id"]!=lineage["evidence_id"] or not current["structural_preflight_passed"]:
            raise ValueError("REVIEWED_EXPORT_LINEAGE_CHANGED")
    panel={"mode":"reviewed","synthetic_fixture":test_fixture,
           "data_origin":"deterministic_test_fixture" if test_fixture else "external_data",
           "providers":[provider],"feature_names":features,"sessions":[sessions[d] for d in sorted(sessions)]}
    _panel(panel)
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
        "missing_selected_symbol_sessions":len(symbols)*len(calendar)-len(used),
        "point_in_time_verified":False,"approved_for_backtest":False,"training_data_authorized":False,
        "source_authenticity_verified_by_software":False,
        "availability_basis":"operator_supplied_actual_maximum_input_availability_receipt",
        "approval_required":"six evidence categories plus exact dataset/configuration signature"}
    report_raw=canonical(report).encode("utf-8")
    sidecar=target.with_suffix(".lineage.json")
    target.parent.mkdir(parents=True,exist_ok=True)
    lock=target.with_suffix(".export.lock")
    fd=os.open(lock,os.O_CREAT|os.O_EXCL|os.O_WRONLY,0o600)
    os.close(fd)
    try:
        for file,body in ((target,raw),(sidecar,report_raw)):
            if file.exists() and file.read_bytes()!=body:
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
    p.add_argument("--output",required=True,type=Path)
    p.add_argument("--max-rows",type=int,default=25000)
    p.add_argument("--memory",default="256MB")
    p.add_argument("--threads",type=int,default=1)
    p.add_argument("--test-fixture",action="store_true")
    args=vars(p.parse_args())
    print(json.dumps(export_gateway_panel(**args),indent=2,allow_nan=False))


if __name__=="__main__":
    main()
