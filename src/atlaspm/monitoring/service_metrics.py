"""Independent heartbeat sampler. Missing observations are gaps, never zeroes or approval."""
from __future__ import annotations

from collections import defaultdict
from contextlib import closing
from datetime import UTC, datetime
import json
import math
import platform
import shutil
import sqlite3
import subprocess
import time

from atlaspm.data.sqlite_recovery import _path
from atlaspm.framework import system_runtime as runtime
from atlaspm.research.financial_events import _time

STORE = runtime.ROOT / "observations.sqlite3"
MAX_ROWS = 100_000


def gpu():
    binary = shutil.which("nvidia-smi")
    if binary:
        try:
            result = subprocess.run([binary, "--query-gpu=index,utilization.gpu,memory.used,memory.total",
                                     "--format=csv,noheader,nounits"], capture_output=True, text=True,
                                    timeout=3, check=True)
            rows = []
            for line in result.stdout.splitlines():
                index, pct, used, total = map(int, line.split(","))
                if index < 0 or not 0 <= pct <= 100 or not 0 <= used <= total:
                    raise ValueError("INVALID_GPU_SAMPLE")
                rows.append({"index": index, "utilization_pct": pct, "memory_mib": used, "capacity_mib": total})
            return rows or None
        except (ValueError, OSError, subprocess.SubprocessError):
            pass
    return None


def _process(pid):
    try:
        import psutil
    except ImportError:
        return None
    try:
        if type(pid) is not int or pid <= 0:
            return None
        process = psutil.Process(pid)
        with process.oneshot():
            times = process.cpu_times()
            return {"rss": process.memory_info().rss, "created": process.create_time(),
                    "cpu": times.user + times.system}
    except (psutil.Error, ValueError):
        return None


def sample():
    now = datetime.now(UTC)
    base = {"at": now.isoformat(), "healthy": False, "gpu": gpu()}
    try:
        info = runtime.status()
        beat = info.get("heartbeat", {})
        services = beat.get("services", {})
        proc = _process(beat["pid"]) if beat.get("pid") else None
        progress = beat.get("updated_at")
        healthy = bool(proc and beat.get("resident") and info["status"] == "RUNNING"
                       and 0 <= (now - _time(progress)).total_seconds() <= 90
                       and proc["created"] <= _time(progress).timestamp() + 1
                       and not info["queue"]["operator_paused"] and not info["queue"]["alerts"]
                       and services and all(not s.get("consecutive_failures") for s in services.values()))
        return {**base, "healthy": healthy, "state": info["status"], "process": proc,
                "run": beat.get("run_id"), "cycles": beat.get("cycles_completed"),
                "services": {k: [v["attempts"], v["latency_ms"]] for k, v in services.items() if "attempts" in v},
                "database_bytes": beat.get("resources", {}).get("monitored_database_bytes"),
                "queue_pending": info["queue"]["visible_pending"]}
    except (KeyError, TypeError, ValueError, OSError, sqlite3.Error):
        return {**base, "state": "INVALID_SNAPSHOT"}


def _stats(values):
    if not values:
        return None
    ordered = sorted(values)
    return {"n": len(values), "max": ordered[-1], **{
        "p" + str(p): ordered[math.ceil(len(values) * p / 100) - 1] for p in (50, 95, 99)}}


def _sessions(start, end):
    import pandas_market_calendars as mcal
    from zoneinfo import ZoneInfo
    zone = ZoneInfo("America/New_York")
    schedule = mcal.get_calendar("NYSE").schedule(start.astimezone(zone).date(), end.astimezone(zone).date())
    return [(row.market_open.to_pydatetime(), row.market_close.to_pydatetime()) for row in schedule.itertuples()]


def coverage(rows):
    """Count consecutive full NYSE sessions including shortened days. Require boundary samples."""
    if len(rows) < 2:
        return {"longest_consecutive_sessions": 0, "sessions": []}
    from bisect import bisect_left, bisect_right
    stamps = [_time(r["at"]) for r in rows]
    if any(b <= a for a, b in zip(stamps, stamps[1:])) or (stamps[-1] - stamps[0]).days > 90:
        raise ValueError("OBSERVATION_TIME_RANGE")
    current = longest = 0
    result = []
    for start, end in _sessions(stamps[0], stamps[-1]):
        first, last = bisect_right(stamps, start) - 1, bisect_left(stamps, end)
        complete = bool(first >= 0 and last < len(rows)
                        and all(row["healthy"] is True for row in rows[first:last + 1])
                        and all((stamps[i + 1] - stamps[i]).total_seconds() <= 90 for i in range(first, last)))
        result.append({"open": start.isoformat(), "close": end.isoformat(), "covered": complete})
        current = current + 1 if complete else 0
        longest = max(longest, current)
    return {"longest_consecutive_sessions": longest, "sessions": result}


def summarize(rows):
    values = defaultdict(list)
    latencies, counters = defaultdict(list), {}
    last, unavailable = None, None
    for row in rows:
        for field in ("database_bytes", "queue_pending", "observer_commit_ms"):
            if row.get(field) is not None:
                values[field].append(row[field])
        if proc := row.get("process"):
            values["rss_bytes"].append(proc["rss"])
            if (last and last.get("process") and last["process"]["created"] == proc["created"]
                    and row["run"] == last["run"]):
                elapsed = (_time(row["at"]) - _time(last["at"])).total_seconds()
                if elapsed > 0:
                    values["cpu_pct_one_core"].append(100 * (proc["cpu"] - last["process"]["cpu"]) / elapsed)
                    values["cycles_per_second"].append((row["cycles"] - last["cycles"]) / elapsed)
        for card in row["gpu"] or ():
            for key in ("utilization_pct", "memory_mib"):
                values[f"gpu_{card['index']}_{key}"].append(card[key])
        for key, (attempt, latency) in row.get("services", {}).items():
            if counters.get(key) != (row["run"], attempt):
                latencies[key].append(latency)
                counters[key] = (row["run"], attempt)
        if last and last["healthy"] and not row["healthy"]:
            unavailable = _time(row["at"])
        if unavailable and row["healthy"]:
            values["observed_recovery_seconds"].append((_time(row["at"]) - unavailable).total_seconds())
            unavailable = None
        last = row
    return {"samples": len(rows), "healthy": sum(row["healthy"] for row in rows),
            "first": rows[0]["at"] if rows else None, "last": last["at"] if last else None,
            "platform": platform.platform(), "python": platform.python_version(),
            "metrics": {k: _stats(v) for k, v in values.items()},
            "sampled_service_ms": {k: _stats(v) for k, v in latencies.items()},
            "unmeasured": ["broker_round_trip", "provider_billing", "order_backlog",
                           "model_forward_only", "market_database_io", "tick_throughput"],
            **coverage(rows), "production_runtime_validated": False, "live_execution_enabled": False}


def observe(*, cycles, interval):
    if type(cycles) is not int or not 1 <= cycles <= 86400 or type(interval) is not int or not 1 <= interval <= 60:
        raise ValueError("OBSERVATION_BOUNDS")
    target = _path(STORE)
    target.parent.mkdir(parents=True, exist_ok=True)
    for suffix in ("-journal", "-wal", "-shm"):
        _path(str(target) + suffix)
    with closing(sqlite3.connect(target, timeout=3)) as db:
        db.execute("CREATE TABLE IF NOT EXISTS observations(id INTEGER PRIMARY KEY, at TEXT UNIQUE, sample TEXT)")
        previous_ms = None
        for index in range(cycles):
            start = time.monotonic()
            row = sample()
            row["observer_commit_ms"] = previous_ms
            written = time.perf_counter()
            with db:
                cursor = db.execute("INSERT INTO observations(at,sample) VALUES (?,?)",
                                    (row["at"], json.dumps(row, allow_nan=False)))
                db.execute("DELETE FROM observations WHERE id<=? OR at < strftime('%Y-%m-%dT%H:%M:%S','now','-90 days')",
                           (cursor.lastrowid - MAX_ROWS,))
            previous_ms = (time.perf_counter() - written) * 1000
            if index + 1 < cycles:
                time.sleep(max(0, start + interval - time.monotonic()))
    return {"status": "OBSERVATIONS_RECORDED", "samples_written": cycles,
            "last_healthy": row["healthy"], "production_runtime_validated": False, "exit_code": 0}


def report():
    target = _path(STORE)
    rows = []
    if target.is_file():
        with closing(sqlite3.connect(target.as_uri() + "?mode=ro", uri=True, timeout=3)) as db:
            rows = [json.loads(value) for value, in db.execute(
                "SELECT sample FROM observations ORDER BY id DESC LIMIT ?", (MAX_ROWS,))][::-1]
    result = summarize(rows)
    return {**result, "status": "OBSERVATION_REPORT", "exit_code": 0 if rows else 1}
