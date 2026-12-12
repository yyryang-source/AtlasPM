"""Bounded licensed file delivery of trades and positional depth; no live wire.

The stream binds one identity, capture session and sequence basis. Collector
sequence continuity is not exchange completeness. Source timestamps stay null
when unavailable. All mutations use the existing market database transaction.
"""
from __future__ import annotations

from contextlib import closing
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from hashlib import sha256
import csv
import io
import json
import math
import os
from pathlib import Path
import re
import sqlite3

from atlaspm.data.api_gateway import _strict_json
from atlaspm.data.market_db import DB_PATH, connect, private_path
from atlaspm.data.provider_policy import local_rights, RIGHTS_ENV
from atlaspm.research.research_contract import validate_identity

FLAGS = {"research_only": True, "approved_for_model_training": False,
         "approved_for_backtest": False, "point_in_time_verified": False,
         "identity_independently_verified": False, "live_execution_enabled": False,
         "broker_order_submission_enabled": False, "external_ai_allowed": False,
         "live_wire_connected": False, "numeric_eligible": False}
MANIFEST_FIELDS = {"schema", "provider", "synthetic_fixture", "security_id", "conid",
                   "asset_type", "currency", "quantity_unit", "price_unit", "stream_id",
                   "session_id", "stream_kind", "sequence_basis", "event_time_basis",
                   "max_depth", "input_sha256", "format"}
EVENT_FIELDS = {"sequence", "event_at", "received_at", "kind", "data"}
MAX_LINE_BYTES = 65536
EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


def _json(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _digest(value):
    return sha256(_json(value).encode()).hexdigest()


def _integer(value, name, low=0, high=2**63-1):
    if type(value) is not int or not low <= value <= high:
        raise ValueError("MICROSTRUCTURE_INVALID_" + name)
    return value


def _name(value, name):
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9._:-]{1,80}", value):
        raise ValueError("MICROSTRUCTURE_INVALID_" + name)
    return value


def time_us(value):
    if not isinstance(value, str) or len(value) > 40:
        raise ValueError("MICROSTRUCTURE_OFFSET_TIMESTAMP_REQUIRED")
    stamp = datetime.fromisoformat(value)
    if stamp.utcoffset() is None:
        raise ValueError("MICROSTRUCTURE_OFFSET_TIMESTAMP_REQUIRED")
    delta = stamp.astimezone(UTC) - EPOCH
    result = (delta.days * 86400 + delta.seconds) * 1000000 + delta.microseconds
    return _integer(result, "TIMESTAMP", 0, 253402300799999999)


def iso_us(value):
    return (EPOCH + timedelta(microseconds=value)).isoformat()


def _number(value, *, positive=False):
    if type(value) not in (int, float) or value < 0 or value > 1e15 or not math.isfinite(value) or (positive and value == 0):
        raise ValueError("MICROSTRUCTURE_INVALID_PRICE_OR_SIZE")
    return float(value)


def manifest(raw):
    if not isinstance(raw, dict) or set(raw) != MANIFEST_FIELDS or raw["schema"] != "atlaspm_microstructure_delivery_v1":
        raise ValueError("MICROSTRUCTURE_MANIFEST_SCHEMA")
    fixture = raw["synthetic_fixture"]
    if type(fixture) is not bool or raw["provider"] != ("synthetic" if fixture else "ibkr"):
        raise ValueError("MICROSTRUCTURE_SOURCE_FIXTURE_SCOPE")
    for key in ("asset_type", "quantity_unit", "price_unit", "stream_kind", "sequence_basis", "event_time_basis", "format"):
        if not isinstance(raw[key], str):
            raise ValueError("MICROSTRUCTURE_MANIFEST_FIELD_TYPE")
    validate_identity(raw["security_id"], fixture)
    _integer(raw["conid"], "CONID", 1)
    if not fixture and raw["security_id"] != "conid:" + str(raw["conid"]):
        raise ValueError("MICROSTRUCTURE_CONID_IDENTITY_MISMATCH")
    units = {"stock": "shares", "etf": "shares", "option": "contracts", "bond": "face_value"}
    if raw["asset_type"] not in units or raw["quantity_unit"] != units[raw["asset_type"]]:
        raise ValueError("MICROSTRUCTURE_QUANTITY_UNIT")
    if not isinstance(raw["currency"], str) or not re.fullmatch(r"[A-Z]{3}", raw["currency"]):
        raise ValueError("MICROSTRUCTURE_CURRENCY")
    if raw["price_unit"] not in {"currency_per_unit", "percent_par"} or (raw["price_unit"] == "percent_par" and raw["asset_type"] != "bond"):
        raise ValueError("MICROSTRUCTURE_PRICE_UNIT")
    for key in ("stream_id", "session_id"):
        _name(raw[key], key.upper())
    if raw["stream_kind"] not in {"ticks", "depth"} or raw["sequence_basis"] != "collector_local":
        raise ValueError("MICROSTRUCTURE_STREAM_OR_SEQUENCE_BASIS")
    if raw["event_time_basis"] not in {"source_reported", "not_provided"}:
        raise ValueError("MICROSTRUCTURE_EVENT_TIME_BASIS")
    # TWS depth callbacks contain neither exchange time nor exchange sequence.
    if not fixture and raw["stream_kind"] == "depth" and raw["event_time_basis"] != "not_provided":
        raise ValueError("IBKR_DEPTH_SOURCE_EVENT_TIME_UNAVAILABLE")
    _integer(raw["max_depth"], "DEPTH_LIMIT", 1, 100)
    if raw["format"] not in {"jsonl", "csv"} or not isinstance(raw["input_sha256"], str) or not re.fullmatch(r"[0-9a-f]{64}", raw["input_sha256"]):
        raise ValueError("MICROSTRUCTURE_FORMAT_OR_HASH")
    return deepcopy(raw)


def _rights(scope):
    if scope["synthetic_fixture"]:
        return "synthetic_test_only", None
    rights = local_rights("ibkr", retention=True)
    return rights["rights_status"], sha256(os.environ[RIGHTS_ENV["ibkr"]].encode()).hexdigest()


def _level(raw):
    if not isinstance(raw, dict) or set(raw) != {"price", "size", "venue"}:
        raise ValueError("MICROSTRUCTURE_LEVEL_SCHEMA")
    return {"price": _number(raw["price"], positive=True), "size": _number(raw["size"]),
            "venue": _name(raw["venue"], "VENUE")}


def normalize(raw, scope):
    if not isinstance(raw, dict) or set(raw) != EVENT_FIELDS:
        raise ValueError("MICROSTRUCTURE_EVENT_SCHEMA")
    seq = _integer(raw["sequence"], "SEQUENCE")
    received = time_us(raw["received_at"])
    event = None if raw["event_at"] is None else time_us(raw["event_at"])
    if (scope["event_time_basis"] == "not_provided") != (event is None) or (event is not None and event > received):
        raise ValueError("MICROSTRUCTURE_EVENT_RECEIPT_CHRONOLOGY")
    kind, data = raw["kind"], raw["data"]
    if not isinstance(kind, str) or not isinstance(data, dict):
        raise ValueError("MICROSTRUCTURE_EVENT_DATA")
    if kind in {"reset", "disconnect"}:
        if set(data) != {"reason"}:
            raise ValueError("MICROSTRUCTURE_RESET_SCHEMA")
        data = {"reason": _name(data["reason"], "RESET_REASON")}
    elif scope["stream_kind"] == "ticks" and kind == "trade":
        if (set(data) != {"price", "size", "venue", "trade_type"}
                or not isinstance(data["trade_type"], str) or data["trade_type"] not in {"Last", "AllLast"}):
            raise ValueError("MICROSTRUCTURE_TRADE_SCHEMA")
        data = {**_level({k: data[k] for k in ("price", "size", "venue")}), "trade_type": data["trade_type"]}
        if data["size"] == 0:
            raise ValueError("MICROSTRUCTURE_ZERO_TRADE_SIZE")
    elif scope["stream_kind"] == "ticks" and kind == "bid_ask":
        if set(data) != {"bid", "ask", "bid_size", "ask_size"}:
            raise ValueError("MICROSTRUCTURE_QUOTE_SCHEMA")
        data = {k: _number(v, positive=k in {"bid", "ask"}) for k, v in data.items()}
    elif scope["stream_kind"] == "depth" and kind == "snapshot":
        if set(data) != {"bids", "asks"}:
            raise ValueError("MICROSTRUCTURE_SNAPSHOT_SCHEMA")
        for side in data:
            if not isinstance(data[side], list) or len(data[side]) > scope["max_depth"]:
                raise ValueError("MICROSTRUCTURE_SNAPSHOT_DEPTH_BUDGET")
        data = {side: [_level(level) for level in levels] for side, levels in data.items()}
    elif scope["stream_kind"] == "depth" and kind in {"insert", "update", "delete"}:
        expected = {"side", "position"} | ({"price", "size", "venue"} if kind != "delete" else set())
        if set(data) != expected or not isinstance(data["side"], str) or data["side"] not in {"bid", "ask"}:
            raise ValueError("MICROSTRUCTURE_DELTA_SCHEMA")
        data = {"side": data["side"], "position": _integer(data["position"], "POSITION", 0, scope["max_depth"]-1),
                **(_level({k: data[k] for k in ("price", "size", "venue")}) if kind != "delete" else {})}
    else:
        raise ValueError("MICROSTRUCTURE_KIND_OUTSIDE_STREAM")
    return {"sequence": seq, "event_at": iso_us(event) if event is not None else None,
            "received_at": iso_us(received), "kind": kind, "data": data}


def initial_state():
    return {"last_sequence": None, "received_at_us": None, "baseline": False,
            "bids": [], "asks": [], "book_valid": False}


def advance(state, event, scope):
    """Pure bounded reconstruction. Every gap invalidates the previous book."""
    state = deepcopy(state)
    quality = []
    seq, received, kind, data = event["sequence"], time_us(event["received_at"]), event["kind"], event["data"]
    if state["last_sequence"] is not None:
        if seq <= state["last_sequence"]:
            raise ValueError("MICROSTRUCTURE_UNORDERED_SEQUENCE")
        if received < state["received_at_us"]:
            raise ValueError("MICROSTRUCTURE_RECEIPT_REGRESSION")
        if seq != state["last_sequence"] + 1:
            quality.append("SEQUENCE_GAP")
            state.update(baseline=False, bids=[], asks=[])
    if kind in {"disconnect", "reset"}:
        state.update(baseline=False, bids=[], asks=[])
        quality.append("DISCONNECTED" if kind == "disconnect" else "RESET_REQUIRES_SNAPSHOT")
    elif kind == "snapshot":
        state.update(baseline=True,
                     bids=[{**level, "received_at_us": received} for level in data["bids"]],
                     asks=[{**level, "received_at_us": received} for level in data["asks"]])
    elif kind in {"insert", "update", "delete"}:
        if not state["baseline"]:
            quality.append("REQUIRES_BASELINE")
        else:
            book = state[data["side"] + "s"]
            position = data["position"]
            if position > len(book) or (kind != "insert" and position == len(book)):
                quality.append("INVALID_POSITION")
                state.update(baseline=False, bids=[], asks=[])
            elif kind == "delete":
                book.pop(position)
            else:
                level = {**{k: data[k] for k in ("price", "size", "venue")}, "received_at_us": received}
                if kind == "update":
                    book[position] = level
                else:
                    book.insert(position, level)
                    del book[scope["max_depth"]:]
    elif kind == "bid_ask" and data["bid"] > data["ask"]:
        quality.append("CROSSED_QUOTE")
    if state["baseline"]:
        bids, asks = state["bids"], state["asks"]
        if (any(a["price"] < b["price"] for a, b in zip(bids, bids[1:]))
                or any(a["price"] > b["price"] for a, b in zip(asks, asks[1:]))):
            quality.append("UNORDERED_BOOK")
        if bids and asks and bids[0]["price"] > asks[0]["price"]:
            quality.append("CROSSED_BOOK")
        if any(q in quality for q in ("UNORDERED_BOOK", "CROSSED_BOOK")):
            state.update(baseline=False, bids=[], asks=[])
    positive_top = bool(state["bids"] and state["asks"] and
                        state["bids"][0]["size"] > 0 and state["asks"][0]["size"] > 0)
    if state["baseline"] and state["bids"] and state["asks"] and not positive_top:
        quality.append("EMPTY_SIZE_BEST_LEVEL")
    state.update(last_sequence=seq, received_at_us=received,
                 book_valid=bool(state["baseline"] and positive_top))
    return state, quality


def _fingerprint(path, max_bytes):
    digest, size = sha256(), 0
    with path.open("rb") as handle:
        while block := handle.read(65536):
            size += len(block)
            if size > max_bytes:
                raise ValueError("MICROSTRUCTURE_INPUT_BYTE_BUDGET")
            digest.update(block)
    return digest.hexdigest(), size


def _records(path, fmt, max_rows, max_bytes, expected_sha256):
    parsed_digest = sha256()
    count = total = 0
    with path.open("rb") as handle:
        header = None
        while line := handle.readline(MAX_LINE_BYTES+1):
            total += len(line)
            if len(line) > MAX_LINE_BYTES or total > max_bytes:
                raise ValueError("MICROSTRUCTURE_LINE_OR_BYTE_BUDGET")
            parsed_digest.update(line)
            text = line.decode("utf-8")
            if fmt == "csv":
                row = next(csv.reader(io.StringIO(text), strict=True))
                if header is None:
                    header = row
                    if len(header) != len(EVENT_FIELDS) or set(header) != EVENT_FIELDS:
                        raise ValueError("MICROSTRUCTURE_CSV_HEADER")
                    continue
                if len(row) != len(header):
                    raise ValueError("MICROSTRUCTURE_CSV_ROW")
                raw = dict(zip(header, row))
                if not re.fullmatch(r"0|[1-9][0-9]{0,18}", raw["sequence"]):
                    raise ValueError("MICROSTRUCTURE_CSV_SEQUENCE")
                raw["sequence"] = int(raw["sequence"])
                raw["event_at"] = raw["event_at"] or None
                raw["data"] = _strict_json(raw["data"])
            else:
                raw = _strict_json(text)
            count += 1
            if count > max_rows:
                raise ValueError("MICROSTRUCTURE_INPUT_ROW_BUDGET")
            yield raw
    if parsed_digest.hexdigest() != expected_sha256:
        raise ValueError("MICROSTRUCTURE_INPUT_CHANGED_DURING_IMPORT")
    if count == 0:
        raise ValueError("MICROSTRUCTURE_EMPTY_DELIVERY")


def _disk_bytes(path):
    return sum(p.stat().st_size for p in (path, Path(str(path)+"-wal"), Path(str(path)+"-shm")) if p.exists())


def ingest(filename, manifest_path, *, database=DB_PATH, max_rows=10000,
           max_bytes=8*1024**2, max_stored_rows=250000, max_database_bytes=512*1024**2):
    """All-or-nothing retained delivery. Never prune another consumer's data."""
    _integer(max_rows, "ROW_BUDGET", 1, 50000)
    _integer(max_bytes, "BYTE_BUDGET", 1, 32*1024**2)
    _integer(max_stored_rows, "STORED_ROW_BUDGET", 1, 1000000)
    _integer(max_database_bytes, "DATABASE_BYTE_BUDGET", 1024*1024, 4*1024**3)
    path, source = private_path(Path(database)), private_path(Path(filename), exists=True)
    with private_path(Path(manifest_path), exists=True).open("rb") as handle:
        data = handle.read(65537)
    if len(data) > 65536:
        raise ValueError("MICROSTRUCTURE_MANIFEST_BYTE_BUDGET")
    spec = manifest(_strict_json(data))
    rights, rights_hash = _rights(spec)
    before, size = _fingerprint(source, max_bytes)
    if before != spec["input_sha256"]:
        raise ValueError("MICROSTRUCTURE_INPUT_HASH_MISMATCH")
    scope = {k: v for k, v in spec.items() if k not in {"input_sha256", "format"}}
    delivery = _digest(spec)
    # Reserve room for normalized rows, indexes, rollback and WAL. SQLite cache
    # spill is disabled below, so the transaction is checked before WAL commit.
    reserve = size * 8 + max_rows * 1024 + 1024**2
    if _disk_bytes(path) + reserve > max_database_bytes:
        raise ValueError("MICROSTRUCTURE_DATABASE_BYTE_BUDGET")
    with closing(connect(path)) as con:
        con.execute("PRAGMA busy_timeout=5000")
        con.execute("PRAGMA cache_spill=OFF")
        con.execute("BEGIN IMMEDIATE")
        imported = time_us(datetime.now(UTC).isoformat())
        try:
            previous = con.execute("SELECT rows_processed,rows_inserted,duplicates FROM microstructure_deliveries WHERE delivery_id=?", (delivery,)).fetchone()
            if previous:
                con.rollback()
                return {**FLAGS, "status": "DELIVERY_ALREADY_RETAINED", "delivery_id": delivery,
                        "rows_processed": previous[0], "rows_inserted": 0, "duplicates": previous[0]}
            row = con.execute("SELECT scope_json,state_json FROM microstructure_streams WHERE stream_id=?", (scope["stream_id"],)).fetchone()
            if row and row[0] != _json(scope):
                raise ValueError("MICROSTRUCTURE_IMMUTABLE_STREAM_SCOPE")
            if con.execute("SELECT COUNT(*) FROM microstructure_deliveries").fetchone()[0] >= 10000:
                raise ValueError("MICROSTRUCTURE_DELIVERY_BUDGET")
            if not row and con.execute("SELECT COUNT(*) FROM microstructure_streams").fetchone()[0] >= 1024:
                raise ValueError("MICROSTRUCTURE_STREAM_BUDGET")
            state = _strict_json(row[1]) if row else initial_state()
            con.execute("INSERT OR IGNORE INTO microstructure_streams VALUES (?,?,?)", (scope["stream_id"], _json(scope), _json(state)))
            con.execute("INSERT INTO microstructure_deliveries VALUES (?,?,?,?,?,?,0,0,0)",
                        (delivery, before, _json(spec), imported, rights, rights_hash))
            retained = con.execute("SELECT COUNT(*) FROM microstructure_events").fetchone()[0]
            processed = inserted = duplicates = 0
            for raw in _records(source, spec["format"], max_rows, max_bytes, before):
                event = normalize(raw, scope)
                received = time_us(event["received_at"])
                if received > imported:
                    raise ValueError("MICROSTRUCTURE_FUTURE_RECEIPT")
                event_hash = _digest(event)
                old = con.execute("SELECT event_sha256 FROM microstructure_events WHERE stream_id=? AND sequence=?",
                                  (scope["stream_id"], event["sequence"])).fetchone()
                processed += 1
                if old:
                    if old[0] != event_hash:
                        raise ValueError("MICROSTRUCTURE_SEQUENCE_CONTENT_CONFLICT")
                    duplicates += 1
                    continue
                if retained + inserted >= max_stored_rows:
                    raise ValueError("MICROSTRUCTURE_STORED_ROW_BUDGET")
                state, quality = advance(state, event, scope)
                con.execute("""INSERT INTO microstructure_events
                    (stream_id,sequence,event_at_us,received_at_us,stored_at_us,kind,payload_json,event_sha256,
                     delivery_id,quality_json,book_valid,source) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                            (scope["stream_id"], event["sequence"], time_us(event["event_at"]) if event["event_at"] else None,
                             received, imported, event["kind"], _json(event), event_hash, delivery,
                             _json(quality), int(state["book_valid"]), scope["provider"]))
                inserted += 1
            con.execute("UPDATE microstructure_streams SET state_json=? WHERE stream_id=?", (_json(state), scope["stream_id"]))
            con.execute("UPDATE microstructure_deliveries SET rows_processed=?,rows_inserted=?,duplicates=? WHERE delivery_id=?",
                        (processed, inserted, duplicates, delivery))
            logical = con.execute("PRAGMA page_count").fetchone()[0] * con.execute("PRAGMA page_size").fetchone()[0]
            if _disk_bytes(path) + 2 * logical + 1024**2 > max_database_bytes:
                raise ValueError("MICROSTRUCTURE_DATABASE_BYTE_BUDGET")
            con.commit()
        except BaseException:
            con.rollback()
            raise
    return {**FLAGS, "status": "LOCAL_FILE_DELIVERY_RETAINED", "delivery_id": delivery,
            "stream_id": scope["stream_id"], "rows_processed": processed, "rows_inserted": inserted,
            "duplicates": duplicates, "book_valid": state["book_valid"], "rights_status": rights,
            "input_sha256": before, "data_origin": "synthetic_fixture" if spec["synthetic_fixture"] else "operator_delivered_not_authenticated_live_wire"}


def _read_event(record, scope, cutoff, rights, rights_hash):
    """Check canonical content and SQL filter columns before trusting a read."""
    event = normalize(_strict_json(record["payload_json"]), scope)
    if _digest(event) != record["event_sha256"]:
        raise ValueError("MICROSTRUCTURE_STORED_EVENT_DIGEST_MISMATCH")
    received = time_us(event["received_at"])
    event_time = time_us(event["event_at"]) if event["event_at"] is not None else None
    if (record["sequence"] != event["sequence"] or record["kind"] != event["kind"]
            or record["received_at_us"] != received or record["event_at_us"] != event_time
            or record["stream_id"] != scope["stream_id"] or record["source"] != scope["provider"]
            or record["stored_at_us"] != record["imported_at_us"]
            or not received <= record["stored_at_us"] <= cutoff):
        raise ValueError("MICROSTRUCTURE_STORED_EVENT_COLUMNS_MISMATCH")
    spec = manifest(_strict_json(record["manifest_json"]))
    if (_digest(spec) != record["delivery_id"] or spec["input_sha256"] != record["input_sha256"]
            or {k: v for k, v in spec.items() if k not in {"input_sha256", "format"}} != scope):
        raise ValueError("MICROSTRUCTURE_STORED_DELIVERY_SCOPE_MISMATCH")
    if record["rights_status"] != rights or record["rights_reference_sha256"] != rights_hash:
        raise ValueError("MICROSTRUCTURE_RETAINED_RIGHTS_SCOPE_CHANGED")
    return event


def read_incremental(dataset, *, stream_id, as_of, after_id=0, limit=1000,
                     database=DB_PATH, include_book=True):
    """Read retained observations, with an optional bounded book at page end.

    Rows must have been imported AND reported received before the cutoff.
    This is not an independently certified historical availability claim.
    Consumers applying deltas need their own preceding snapshot baseline.
    """
    wanted = {"trade_ticks": "ticks", "depth_events": "depth"}.get(dataset) if isinstance(dataset, str) else None
    if wanted is None:
        raise ValueError("MICROSTRUCTURE_UNKNOWN_DATASET")
    _name(stream_id, "STREAM_ID")
    _integer(after_id, "CURSOR")
    _integer(limit, "QUERY_LIMIT", 1, 10000)
    if type(include_book) is not bool:
        raise ValueError("MICROSTRUCTURE_INCLUDE_BOOK_BOOLEAN")
    cutoff = time_us(as_of)
    path = private_path(Path(database), exists=True)
    with closing(sqlite3.connect(path.as_uri()+"?mode=ro", uri=True)) as con:
        con.row_factory = sqlite3.Row
        con.execute("PRAGMA query_only=ON")
        con.execute("BEGIN")
        row = con.execute("SELECT scope_json FROM microstructure_streams WHERE stream_id=?", (stream_id,)).fetchone()
        if row is None:
            raise ValueError("MICROSTRUCTURE_STREAM_MISSING")
        scope = _strict_json(row[0])
        manifest({**scope, "input_sha256": "0"*64, "format": "jsonl"})
        if scope["stream_kind"] != wanted:
            raise ValueError("MICROSTRUCTURE_DATASET_STREAM_MISMATCH")
        rights, rights_hash = _rights(scope)
        cursor = con.execute("""SELECT e.*,d.input_sha256,d.rights_status,d.rights_reference_sha256,d.imported_at_us,d.manifest_json
            FROM microstructure_events e JOIN microstructure_deliveries d USING(delivery_id)
            WHERE e.stream_id=? AND e.id>? AND e.received_at_us<=? AND e.stored_at_us<=?
            ORDER BY e.id LIMIT ?""", (stream_id, after_id, cutoff, cutoff, limit+1))
        events = []
        total_bytes = 0
        has_more = False
        for record in cursor:
            if len(events) == limit:
                has_more = True
                break
            total_bytes += len(record["payload_json"].encode()) + 1024
            if total_bytes > 8*1024**2:
                raise ValueError("MICROSTRUCTURE_QUERY_BYTE_BUDGET_REDUCE_LIMIT")
            event = _read_event(record, scope, cutoff, rights, rights_hash)
            events.append({**event, "id": record["id"], "stored_at": iso_us(record["stored_at_us"]),
                           "event_sha256": record["event_sha256"], "delivery_id": record["delivery_id"],
                           "input_sha256": record["input_sha256"], "quality": json.loads(record["quality_json"]),
                           "book_valid": bool(record["book_valid"]), "rights_status": rights})
        next_id = events[-1]["id"] if events else after_id
        book = {"status": "NOT_REQUESTED", "book_valid": False, "bids": [], "asks": []}
        if include_book and wanted == "depth":
            anchor = con.execute("""SELECT id FROM microstructure_events WHERE stream_id=? AND kind='snapshot'
                AND id<=? AND received_at_us<=? AND stored_at_us<=? ORDER BY id DESC LIMIT 1""",
                                 (stream_id, next_id, cutoff, cutoff)).fetchone()
            state = initial_state()
            count = replay_bytes = 0
            evidence = {}
            if anchor:
                replay = con.execute("""SELECT e.*,d.input_sha256,d.rights_status,d.rights_reference_sha256,d.imported_at_us,d.manifest_json
                    FROM microstructure_events e JOIN microstructure_deliveries d USING(delivery_id)
                    WHERE e.stream_id=? AND e.id>=? AND e.id<=? AND e.received_at_us<=? AND e.stored_at_us<=?
                    ORDER BY e.id LIMIT 25001""", (stream_id, anchor[0], next_id, cutoff, cutoff))
                for item in replay:
                    count += 1
                    replay_bytes += len(item["payload_json"].encode())
                    if count > 25000 or replay_bytes > 32*1024**2:
                        raise ValueError("MICROSTRUCTURE_RECONSTRUCTION_BUDGET_REQUEST_NEW_SNAPSHOT")
                    event = _read_event(item, scope, cutoff, rights, rights_hash)
                    state, _ = advance(state, event, scope)
                    evidence[item["input_sha256"]] = {"sha256": item["input_sha256"], "received_at": iso_us(item["stored_at_us"]),
                        "available_at": None, "source": scope["provider"], "rights_status": rights}
                    if len(evidence) > 32:
                        raise ValueError("MICROSTRUCTURE_RECONSTRUCTION_LINEAGE_BUDGET_REQUEST_NEW_SNAPSHOT")
            book = {**state, "status": "RECONSTRUCTED_VALID" if state["book_valid"] else "REQUIRES_VALID_SNAPSHOT_OR_SIDES",
                    "at_event_id": next_id, "replayed_rows": count, "evidence": list(evidence.values())}
    return {**FLAGS, "schema": "atlaspm_microstructure_query_v1", "dataset": dataset,
            "scope": scope, "as_of": iso_us(cutoff), "events": events, "next_after_id": next_id,
            "has_more": has_more, "book": book, "rights_status": rights,
            "events_require_prior_baseline": wanted == "depth" and bool(events) and events[0]["kind"] != "snapshot",
            "retained_receipt_cutoff_applied": True, "source_event_time_verified": False,
            "exchange_sequence_available": False, "coverage_verified": False}


def main():
    import argparse
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", type=Path, default=DB_PATH)
    actions = parser.add_subparsers(dest="action", required=True)
    load = actions.add_parser("ingest")
    load.add_argument("--file", type=Path, required=True)
    load.add_argument("--manifest", type=Path, required=True)
    load.add_argument("--max-rows", type=int, default=10000)
    load.add_argument("--max-bytes", type=int, default=8*1024**2)
    load.add_argument("--max-stored-rows", type=int, default=250000)
    load.add_argument("--max-database-bytes", type=int, default=512*1024**2)
    query = actions.add_parser("query")
    query.add_argument("--dataset", choices=("trade_ticks", "depth_events"), required=True)
    query.add_argument("--stream-id", required=True)
    query.add_argument("--as-of", required=True)
    query.add_argument("--after-id", type=int, default=0)
    query.add_argument("--limit", type=int, default=1000)
    query.add_argument("--without-book", action="store_true")
    args = parser.parse_args()
    if args.action == "ingest":
        result = ingest(args.file, args.manifest, database=args.database, max_rows=args.max_rows,
                        max_bytes=args.max_bytes, max_stored_rows=args.max_stored_rows,
                        max_database_bytes=args.max_database_bytes)
    else:
        from atlaspm.data.unified import read_microstructure
        result = read_microstructure(args.dataset, stream_id=args.stream_id, as_of=args.as_of,
                                     after_id=args.after_id, limit=args.limit, database=args.database,
                                     include_book=not args.without_book)
    print(json.dumps(result, allow_nan=False, indent=2))


if __name__ == "__main__":
    main()
