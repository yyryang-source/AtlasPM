"""Local maintenance using the same scoped approvals, stores and worker fence as the CLI."""
from __future__ import annotations

from contextlib import closing
from datetime import UTC, datetime
import os
from pathlib import Path
import sqlite3

from atlaspm.data.sqlite_recovery import _path
from atlaspm.framework import runtime_health, system_runtime as runtime
from atlaspm.research.training_registry import digest

ACTIONS = {"backup", "restore", "verify-backup", "certify-data", "approve", "deploy", "rollback"}
AUDIT = runtime.ROOT / "operations.sqlite3"


def _fields(value, required, optional=()):
    if not isinstance(value, dict) or not set(required) <= value.keys() <= set(required) | set(optional):
        raise ValueError("OPERATIONS_REQUEST_SCHEMA")


def certification(request, registry):
    """Re-evaluate the signed, currently valid review. No self-grant or scope conversion."""
    from atlaspm.research import reviewed_backtest, reviewed_training
    _fields(request, ("scope", "request_id"))
    scope = request["scope"]
    if scope not in ("training", "backtest"):
        raise ValueError("CERTIFICATION_SCOPE")
    import re
    if not isinstance(request["request_id"], str) or not re.fullmatch("[0-9a-f]{64}", request["request_id"]):
        raise ValueError("CERTIFICATION_REQUEST_ID")
    review = reviewed_training if scope == "training" else reviewed_backtest
    state = review.status(registry_path=registry, request_id=request["request_id"])
    allowed = state.get("training_data_authorized" if scope == "training" else "formal_backtest_authorized") is True
    return {**runtime.FLAGS, "status": state["state"], "scope": scope, "scope_authorized": allowed,
            "request_id": request["request_id"], "review_sha256": state.get("event_sha256"),
            "live_data_certified": False, "exit_code": int(not allowed)}


def maintenance(action, request):
    """Restore only to unused isolated locations. Never replace the active service's files."""
    from atlaspm.data import lake_recovery, sqlite_recovery
    if action not in {"backup", "restore", "verify-backup"}:
        raise ValueError("MAINTENANCE_ACTION")
    common = {"scope", "identifier", "retention_reviewed"}
    if action == "restore":
        common.add("destination")
    _fields(request, common, {"months", "scopes", "quiescent", "registry_path"} if action == "backup" else ())
    scope = request["scope"]
    if request["retention_reviewed"] is not True:
        raise ValueError("RETENTION_REVIEW_REQUIRED")
    if scope not in ("queue", "market", "research_registry", "lake"):
        raise ValueError("RECOVERY_SCOPE")
    if action == "backup":
        if scope == "lake":
            common.update({"months", "scopes", "quiescent"})
        elif scope == "research_registry":
            common.add("registry_path")
    _fields(request, common)
    module = {"queue": runtime_health, "market": sqlite_recovery, "research_registry": sqlite_recovery,
              "lake": lake_recovery}[scope]
    params = {k: v for k, v in request.items() if k != "scope"}
    if scope == "queue":
        params.pop("retention_reviewed")
    with runtime.WorkerLease():
        if action == "backup":
            if scope == "research_registry":
                if not isinstance(params["registry_path"], str) or not params["registry_path"]:
                    raise ValueError("REGISTRY_PATH_REQUIRED")
                params["registry_path"] = _path(params["registry_path"])
            result = module.backup(**params)
        else:
            verify = module.verify_copy if scope == "queue" else module.verify
            verified = verify(**{k: v for k, v in params.items() if k != "destination"})
            if module is sqlite_recovery and verified.get("scope", "market") != scope:
                raise ValueError("RECOVERY_SCOPE_MISMATCH")
            result = module.restore_isolated(**params) if action == "restore" else verified
    return {**runtime.FLAGS, "scope": scope, "result": result, "active_files_replaced": False,
            "status": {"backup": "BACKUP_COMPLETE", "restore": "ISOLATED_RESTORE_COMPLETE",
                       "verify-backup": "BACKUP_VERIFIED"}[action], "exit_code": 0}


def _audit(action, request_digest, state):
    """Append only digests and allowlisted status fields. Never log paths, raw inputs, exceptions or signatures."""
    target = _path(AUDIT)
    target.parent.mkdir(parents=True, exist_ok=True)
    for suffix in ("-journal", "-wal", "-shm"):
        _path(str(target) + suffix)
    with closing(sqlite3.connect(target, timeout=3)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("""CREATE TABLE IF NOT EXISTS operations(
            seq INTEGER PRIMARY KEY, at TEXT NOT NULL, actor TEXT NOT NULL, action TEXT NOT NULL,
            request TEXT NOT NULL, status TEXT NOT NULL, previous TEXT NOT NULL, hash TEXT NOT NULL UNIQUE)""")
        last = db.execute("SELECT hash FROM operations ORDER BY seq DESC LIMIT 1").fetchone()
        fields = [datetime.now(UTC).isoformat(), str(os.getuid()) if hasattr(os, 'getuid') else 'local-os',
                  action, request_digest, state, last[0] if last else "0" * 64]
        db.execute("INSERT INTO operations VALUES(NULL,?,?,?,?,?,?,?)", (*fields, digest(fields)))


def audit_summary():
    target = _path(AUDIT)
    if not target.exists():
        return {"entries": 0, "state": "EMPTY"}
    previous, count, latest = "0" * 64, 0, []
    with closing(sqlite3.connect(target.as_uri() + "?mode=ro", uri=True, timeout=2)) as db:
        for row in db.execute("SELECT * FROM operations ORDER BY seq"):
            if row[0] != count + 1 or row[-2] != previous or digest(row[1:-1]) != row[-1]:
                raise ValueError("OPERATION_AUDIT_CHAIN_BROKEN")
            previous, count = row[-1], count + 1
            latest = [*latest[-9:], {"time": row[1], "action": row[3], "status": row[5]}]
    return {"entries": count, "state": "CHAIN_CONSISTENT", "sha256": previous, "latest": latest}


def run(action, request, *, registry, config_path):
    from atlaspm.framework import release_control
    if action not in ACTIONS:
        raise ValueError("OPERATIONS_ACTION")
    fingerprint = digest(request)
    _audit(action, fingerprint, "REQUESTED")
    try:
        if action == "certify-data":
            report = certification(request, registry)
        elif action in {"approve", "deploy", "rollback"}:
            report = release_control.apply(action, request, Path(config_path))
        else:
            report = maintenance(action, request)
    except Exception:
        _audit(action, fingerprint, "FAILED")
        raise
    _audit(action, fingerprint, report["status"])
    return report
