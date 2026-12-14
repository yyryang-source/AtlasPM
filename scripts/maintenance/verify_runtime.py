"""Bounded offline runtime endurance, recovery and resource acceptance.

All state is created in a disposable working directory. The inbox receives
explicitly labelled synthetic SEC-shaped fixtures; no vendor connection or
model inference occurs. This is not unattended production soak certification.
"""
from __future__ import annotations

import argparse
from contextlib import chdir, closing
from copy import deepcopy
from datetime import UTC, datetime
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
import tracemalloc
from unittest.mock import patch

from atlaspm.framework import configuration, system_runtime
from atlaspm.framework.autonomous_cycle import multiasset_fixture
from atlaspm.research import alpha_inbox, event_queue
from atlaspm.research.financial_events import normalize, _digest
from atlaspm.research.training_benchmark import peak_bytes


def _event(number, stamp):
    return normalize({"provider": "synthetic", "source_id": "SYN:runtime-" + str(number),
        "kind": "price_move", "subjects": ["SYN:AAA"], "published_at": stamp,
        "first_available_at": stamp, "effective_at": None,
        "evidence_sha256": _digest(["synthetic_runtime_acceptance", number]),
        "delivery": "file", "expiry_seconds": 3600}, received_at=stamp)


def _crash_recovery():
    """Actually terminate a child holding the singleton lease, then reacquire."""
    code = """from atlaspm.framework.system_runtime import WorkerLease
from pathlib import Path
import time
with WorkerLease():
    Path('local_data/child.ready').write_text('synthetic-lock-owner', encoding='utf-8')
    time.sleep(300)
"""
    env = {k: v for k, v in os.environ.items() if k not in {"PYTHONPATH", "PYTHONHOME"}}
    child = subprocess.Popen([sys.executable, "-I", "-c", code], env=env,
                             stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    blocked = False
    try:
        deadline = time.monotonic() + 15
        ready = Path("local_data/child.ready")
        while not ready.exists() and child.poll() is None and time.monotonic() < deadline:
            time.sleep(.02)
        if not ready.exists():
            raise ValueError("CHILD_RUNTIME_LEASE_START_FAILED")
        try:
            with system_runtime.WorkerLease():
                raise ValueError("SECOND_RUNTIME_WORKER_ENTERED")
        except ValueError as exc:
            if str(exc) != "RUNTIME_ALREADY_RUNNING":
                raise
            blocked = True
    finally:
        if child.poll() is None:
            child.kill()
        child.communicate(timeout=15)
    with system_runtime.WorkerLease():
        reacquired = True
    return {"concurrent_worker_rejected": blocked, "lease_reacquired_after_kill": reacquired}


def acceptance(*, cycles=60, paced=True):
    if type(cycles) is not int or not 2 <= cycles <= 600 or type(paced) is not bool:
        raise ValueError("RUNTIME_ACCEPTANCE_BOUNDS")
    started, cpu = time.perf_counter(), time.process_time()
    checks = {}
    with TemporaryDirectory(prefix="atlaspm-synthetic-runtime-") as temp, chdir(temp):
        system_runtime.setup()
        checks.update(_crash_recovery())
        stamp = datetime.now(UTC).isoformat()
        # Persist a pending event, then recover it through the existing queue.
        event_queue.enqueue([_event("interrupted", stamp)])
        recovered = event_queue.drain(as_of=stamp)
        checks["pending_event_recovered"] = recovered["completed"] == 1
        checkpoint = Path("local_data/interrupted.oms-fixture.json")
        partial = multiasset_fixture(checkpoint=checkpoint, event_count=3)
        complete = multiasset_fixture(checkpoint=checkpoint)
        repeated = multiasset_fixture(checkpoint=checkpoint)
        checks["oms_interrupted_prefix_resumed"] = (partial["events"] == 3 and
            complete["report"]["decision"] == "PAPER_REPLAY_COMPLETED" and
            repeated["checkpoint_reused"] and repeated["result_sha256"] == complete["result_sha256"])
        config = deepcopy(configuration.DEFAULTS)
        config["sources"]["queue"] = False
        config["runtime"].update(cycles=cycles, interval_seconds=1, max_memory_mib=4096)
        work = {"events": 0, "inbox": 0, "decisions": 0, "duplicate_rejections": 0}
        clock_value = [0.]

        def sample():
            index = work["events"]
            event = _event(index, stamp)
            added = event_queue.enqueue([event])["added"]
            duplicate = event_queue.enqueue([event])["added"]
            drained = event_queue.drain(as_of=stamp)
            if (added, duplicate, drained["completed"]) != (1, 0, 1):
                raise ValueError("SYNTHETIC_QUEUE_LIFECYCLE_FAILED")
            # Source-shaped fixture is confined to this disposable test database.
            evidence = {"provider": "sec", "text": json.dumps({"synthetic_fixture": True,
                "notice": "SYNTHETIC ACCEPTANCE ONLY; NOT A REAL SEC FILING", "sequence": index}),
                "symbols": ["AAA"], "received_at": stamp, "source_revision": "SYN:runtime:" + str(index)}
            fresh = alpha_inbox.ingest(**evidence)
            duplicate_inbox = alpha_inbox.ingest(**evidence)
            decision = alpha_inbox.run_once(universe=["AAA"], model="synthetic:acceptance",
                inference=lambda *_args, **_kwargs: {"status": "NO_TRADE", "opportunities": []})
            if fresh != 1 or duplicate_inbox != 0 or decision["status"] != "NO_TRADE":
                raise ValueError("SYNTHETIC_INBOX_LIFECYCLE_FAILED")
            work["events"] += 1
            work["inbox"] += fresh
            work["decisions"] += 1
            work["duplicate_rejections"] += 2
            return {"status": "SYNTHETIC_SAMPLE_COMPLETE"}

        def no_network(*_args, **_kwargs):
            raise RuntimeError("NETWORK_FORBIDDEN_IN_RUNTIME_ACCEPTANCE")

        tracemalloc.start()
        try:
            with patch("socket.socket.connect", side_effect=no_network), \
                 patch("urllib.request.OpenerDirector.open", side_effect=no_network), \
                 patch.dict(os.environ, {"ATLASPM_ENABLE_SEC": "1"}):
                result = system_runtime.monitor(config, tasks={"synthetic_fixture": (1, sample)},
                    **({} if paced else {"clock": lambda: clock_value[0],
                        "sleep": lambda seconds: clock_value.__setitem__(0, clock_value[0] + seconds)}))
            current, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
        checks["runtime_completed"] = result["status"] == "COMPLETED" and result["cycles_completed"] == cycles
        checks["all_samples_completed"] = work["events"] == work["inbox"] == work["decisions"] == cycles
        checks["duplicate_rejections"] = work["duplicate_rejections"] == cycles * 2
        items = event_queue._read_state(event_queue.PATH)
        checks["queue_no_pending"] = len(items) == cycles + 1 and all(row["state"] == "completed" for row in items.values())
        with closing(alpha_inbox.connect(alpha_inbox.PATH)) as db:
            evidence_count = db.execute("SELECT count(*) FROM evidence").fetchone()[0]
            decision_count = db.execute("SELECT count(*) FROM decisions").fetchone()[0]
            checks["inbox_integrity"] = db.execute("PRAGMA quick_check(1)").fetchall() == [("ok",)]
            checks["inbox_counts"] = evidence_count == decision_count == cycles
            checks["worker_claims_released"] = db.execute("SELECT count(*) FROM worker_claims").fetchone()[0] == 0
        files = list(Path("local_data").rglob("*"))
        storage = sum(p.stat().st_size for p in files if p.is_file())
        checks["memory_and_storage_bounded"] = peak < 128 * 1024**2 and storage < 32 * 1024**2
        metrics = {"wall_seconds": time.perf_counter() - started, "cpu_seconds": time.process_time() - cpu,
                   "process_lifetime_peak_rss_bytes": peak_bytes(), "tracemalloc_peak_bytes": peak,
                   "tracemalloc_current_bytes": current, "temporary_state_bytes": storage,
                   "queue_records": len(items), "inbox_records": evidence_count,
                   "decision_records": decision_count, **work}
    return {"status": "OFFLINE_RUNTIME_ACCEPTANCE_PASS" if all(checks.values()) else "OFFLINE_RUNTIME_ACCEPTANCE_FAIL",
            "checks": checks, "metrics": metrics, "cycles": cycles, "paced_wall_clock": paced,
            "scope": "disposable_synthetic_runtime_endurance", "network_calls": 0,
            "inbox_data": "synthetic_sec_schema_fixtures_not_authenticated_data",
            "model_response": "deterministic_no_trade_fixture_not_model_inference",
            "live_execution_enabled": False, "broker_side_effects": False,
            "production_soak_certified": False}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cycles", type=int, default=60)
    parser.add_argument("--accelerated", action="store_true", help="Deterministic virtual scheduler time; not wall-clock soak")
    args = parser.parse_args()
    result = acceptance(cycles=args.cycles, paced=not args.accelerated)
    print(json.dumps(result, indent=2, allow_nan=False))
    return int(result["status"] != "OFFLINE_RUNTIME_ACCEPTANCE_PASS")


if __name__ == "__main__":
    raise SystemExit(main())
