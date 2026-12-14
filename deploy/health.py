"""Check that the actual resident process owns the worker lease and is making progress."""
import os

from atlaspm.framework.system_runtime import WorkerLease, status


def healthy():
    result = status()
    snapshot = result.get("heartbeat", {})
    if (result["status"] not in {"RUNNING", "PAUSED"} or not snapshot.get("resident")
            or result["heartbeat_stale"] or result["heartbeat_age_seconds"] > 90
            or any(item["status"] == "BACKOFF" for item in snapshot.get("services", {}).values())):
        return False
    os.kill(snapshot["pid"], 0)
    try:
        with WorkerLease():
            return False
    except ValueError as exc:
        return str(exc) == "RUNTIME_ALREADY_RUNNING"


if __name__ == "__main__":
    raise SystemExit(0 if healthy() else 1)
