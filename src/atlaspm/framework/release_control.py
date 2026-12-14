"""Verify externally signed release evidence and atomically activate paused runtime configurations.

No signing key, implicit owner consent, or execution switch is part of this module.
"""
from __future__ import annotations

from datetime import UTC, datetime, timedelta
from hashlib import sha256
import os
from pathlib import Path
import re
import stat
import tomllib

from atlaspm.data.api_gateway import _strict_json
from atlaspm.data.sec_download import _atomic_write
from atlaspm.data.sqlite_recovery import _path
from atlaspm.framework import configuration, system_runtime as runtime
from atlaspm.research.financial_events import _time
from atlaspm.research.training_registry import canonical, digest

ROOT = runtime.ROOT / "releases"
SCOPE = {"artifact", "configuration", "model", "risk", "strategy", "assets", "data_rights",
         "broker_account", "acceptance"}
ROLES = {"engineering": ("SOFTWARE_COMPLETE", "OFFLINE_VALIDATED"),
         "security": ("SECURITY_VALIDATED",),
         "operations": ("DEPLOYMENT_VALIDATED", "API_CONFIGURATION_COMPLETE", "PRODUCTION_RUNTIME_VALIDATED"),
         "data": ("LIVE_DATA_CERTIFIED", "TRAINING_DATA_CERTIFIED"),
         "model": ("PRODUCTION_MODEL_APPROVED",), "broker": ("PAPER_TRADING_VALIDATED",),
         "owner": ("OWNER_APPROVAL_RECEIVED",)}
SHA = re.compile("[a-f0-9]{64}")


def _sha(value):
    if not isinstance(value, str) or not SHA.fullmatch(value):
        raise ValueError("RELEASE_INVALID_SHA256")
    return value


def package_digest():
    root = Path(__file__).resolve().parents[1]
    return digest({p.relative_to(root).as_posix(): sha256(p.read_bytes()).hexdigest()
                   for p in sorted(root.rglob("*.py"))})


def _read(path, limit=65536):
    with _path(path).open("rb") as handle:
        value = handle.read(limit + 1)
    if not value or len(value) > limit:
        raise ValueError("RELEASE_FILE_BOUND")
    return value


def _file_hash(path):
    p = _path(path)
    if not p.is_file() or not 0 < p.stat().st_size <= 64 * 1024**3:
        raise ValueError("RELEASE_FILE_BOUND")
    before = p.stat()
    with p.open("rb") as handle:
        h = sha256()
        for chunk in iter(lambda: handle.read(1024**2), b""):
            h.update(chunk)
    after = p.stat()
    if (before.st_ino, before.st_mtime_ns, before.st_size) != (after.st_ino, after.st_mtime_ns, after.st_size):
        raise ValueError("RELEASE_FILE_CHANGED")
    return h.hexdigest()


def _trust():
    # This path belongs to the service launcher, never to a request or .env.
    path = Path(os.environ.get("ATLASPM_RELEASE_TRUST", ""))
    if (not path.is_absolute() or path.resolve() != path or not path.is_file()
            or path.is_relative_to(Path.cwd().resolve() / "local_data")
            or os.name == "posix" and path.stat().st_mode & (stat.S_IWGRP | stat.S_IWOTH)):
        raise ValueError("RELEASE_EXTERNAL_TRUST_REQUIRED")
    with path.open("rb") as stream:
        raw = stream.read(65537)
    if len(raw) > 65536:
        raise ValueError("RELEASE_TRUST_SIZE")
    trust = _strict_json(raw)
    if (set(trust) != {"commit", "package_sha256", "keys", "revoked"}
            or not re.fullmatch("[0-9a-f]{40}", trust["commit"])
            or _sha(trust["package_sha256"]) != package_digest()
            or not isinstance(trust["keys"], dict) or not set(trust["keys"]) <= ROLES.keys()
            or not isinstance(trust["revoked"], list)):
        raise ValueError("RELEASE_TRUST_INVALID_OR_BUILD_CHANGED")
    keys = [_sha(key) for key in trust["keys"].values()]
    if len(keys) != len(set(keys)) or any(not _sha(v) for v in trust["revoked"]):
        raise ValueError("RELEASE_KEY_SEPARATION_REQUIRED")
    return trust


def _verify(body, signatures, roles):
    try:
        from cryptography.exceptions import InvalidSignature
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
    except ImportError:
        raise ValueError("OPERATIONS_EXTRA_REQUIRED") from None
    trust = _trust()
    if (body["commit"] != trust["commit"] or body["package_sha256"] != trust["package_sha256"]
            or digest(body) in trust["revoked"] or not isinstance(signatures, dict)
            or signatures.keys() != set(roles)):
        raise ValueError("RELEASE_UNTRUSTED_OR_REVOKED")
    issued, expires = _time(body["issued_at"]), _time(body["expires_at"])
    if not issued <= datetime.now(UTC) < expires <= issued + timedelta(days=7):
        raise ValueError("RELEASE_APPROVAL_NOT_CURRENT")
    for role in roles:
        key = trust["keys"].get(role)
        signature = signatures[role]
        if not key or not isinstance(signature, str) or not re.fullmatch("[0-9a-f]{128}", signature):
            raise ValueError("RELEASE_SIGNATURE_REQUIRED")
        message = canonical({"domain": "atlaspm/v1", "role": role, "body": body}).encode()
        try:
            Ed25519PublicKey.from_public_bytes(bytes.fromhex(key)).verify(bytes.fromhex(signature), message)
        except InvalidSignature:
            raise ValueError("RELEASE_SIGNATURE_INVALID") from None


def _config_bytes(request, target):
    body = request["body"]
    if (set(body) != {"action", "commit", "package_sha256", "issued_at", "expires_at",
                      "current_sha256", "candidate_sha256"} or body["action"] not in {"deploy", "rollback"}):
        raise ValueError("CONFIGURATION_APPROVAL_SCHEMA")
    current, candidate = _read(target), _read(request["candidate"])
    if (sha256(current).hexdigest() != _sha(body["current_sha256"])
            or sha256(candidate).hexdigest() != _sha(body["candidate_sha256"])
            or current == candidate):
        raise ValueError("CONFIGURATION_STALE_OR_CHANGED")
    configuration.validate(tomllib.loads(candidate.decode("utf-8")))
    if body["action"] == "rollback" and _read(ROOT / (body["candidate_sha256"] + ".toml")) != candidate:
        raise ValueError("ROLLBACK_NOT_ARCHIVED")
    _verify(body, request["signatures"], ("operations",))
    return current, candidate


def _sync(stream, data):
    stream.write(data)
    stream.flush()
    os.fsync(stream.fileno())


def apply(action, request, config_path):
    if set(request) != {"body", "signatures", "candidate"} or not isinstance(request["body"], dict):
        raise ValueError("SIGNED_CONFIGURATION_REQUEST_REQUIRED")
    body = request["body"]
    if action not in ("approve", body.get("action")):
        raise ValueError("APPROVAL_WRONG_OPERATION")
    target = _path(config_path)
    if target != _path(configuration.DEFAULT_PATH):
        raise ValueError("CANONICAL_CONFIGURATION_REQUIRED")
    with runtime.WorkerLease():
        if not runtime._paused():
            raise ValueError("PAUSED_RUNTIME_REQUIRED")
        current, candidate = _config_bytes(request, target)
        receipt = _path(ROOT / (digest(body) + ".approved"))
        receipt.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        used = _path(ROOT / (digest(body) + ".used"))
        if used.exists():
            raise ValueError("CONFIGURATION_APPROVAL_ALREADY_CONSUMED")
        if action == "approve":
            # A receipt contains no signing material. Recheck the signatures at activation.
            _atomic_write(receipt, lambda f: _sync(f, digest(request).encode()))
            state = "OPERATIONS_SIGNATURE_VERIFIED"
        else:
            if not receipt.exists() or _read(receipt) != digest(request).encode():
                raise ValueError("PRIOR_OPERATIONS_APPROVAL_REQUIRED")
            archive = _path(ROOT / (body["current_sha256"] + ".toml"))
            if archive.exists() and _read(archive) != current:
                raise ValueError("ROLLBACK_SNAPSHOT_CORRUPT")
            _atomic_write(archive, lambda f: _sync(f, current))
            if _read(target) != current or not runtime._paused():
                raise ValueError("CONFIGURATION_CHANGED_OR_WORKER_RESUMED")
            # Consume first. A crash between these writes requires fresh operator review.
            with used.open("xb") as f:
                _sync(f, digest(request).encode())
            _atomic_write(target, lambda f: _sync(f, candidate))
            state = "CONFIGURATION_DEPLOYED" if action == "deploy" else "CONFIGURATION_ROLLED_BACK"
    return {**runtime.FLAGS, "status": state, "scope": "runtime_configuration_only",
            "approval_sha256": digest(body), "automatic_resume": False, "exit_code": 0}


def preflight(config, config_path, request=None):
    """Verify actual local bytes against a signed acceptance package. Never convert it to trading authority."""
    report = runtime.doctor(config)
    checks = {gate: False for gates in ROLES.values() for gate in gates}
    checks["LIVE_TRADING_ENABLED"] = False
    blockers = list(report["blockers"])
    if runtime._paused():
        blockers.append("OPERATOR_PAUSED")
    if request is not None:
        if set(request) != {"body", "signatures", "files"}:
            raise ValueError("RELEASE_PACKAGE_SCHEMA")
        body, files = request["body"], request["files"]
        if (not isinstance(body, dict) or set(body) != {"commit", "package_sha256", "files_sha256",
                "environment", "model_version", "risk_version", "issued_at", "expires_at", "action"}
                or body["action"] != "release-review" or body["environment"] != "LIVE"
                or not isinstance(files, dict) or set(files) != SCOPE or set(body["files_sha256"]) != SCOPE
                or not all(re.fullmatch("[A-Za-z0-9_.-]{1,96}", body[k]) for k in ("model_version", "risk_version"))
                or _path(files["configuration"]) != _path(config_path)
                or len({_path(p) for p in files.values()}) != len(SCOPE)):
            raise ValueError("RELEASE_BINDING_SCHEMA")
        _verify(body, request["signatures"], ROLES)
        for key, path in files.items():
            if _file_hash(path) != _sha(body["files_sha256"][key]):
                raise ValueError("RELEASE_BINDING_CHANGED")
        evidence = _strict_json(_read(files["acceptance"], 1024**2))
        if (set(evidence) != set(checks) - {"LIVE_TRADING_ENABLED", "OWNER_APPROVAL_RECEIVED"}
                or any(v is not True for v in evidence.values())):
            raise ValueError("RELEASE_ACCEPTANCE_INCOMPLETE")
        # A signed external assertion is distinct from actual engineering closure.
        checks.update(evidence)
        checks["OWNER_APPROVAL_RECEIVED"] = True
    else:
        blockers.append("SIGNED_RELEASE_EVIDENCE_REQUIRED")
    checks["SOFTWARE_COMPLETE"] = False
    blockers.append("PRODUCTION_SOFTWARE_GAPS")
    return {**runtime.FLAGS, "status": "PRODUCTION_BLOCKED", "exit_code": 1,
            "local_configuration": report["status"], "package_sha256": package_digest(),
            "gates": checks, "blockers": blockers, "trading_authority": False}
