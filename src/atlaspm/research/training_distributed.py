"""Bounded, single-host PyTorch sequence training and sharded inference.

The parent owns admission, exchange-calendar folds, and artifact publication.
Workers receive only a numerical fold, fit settings and the checkpoint identity.
"""
from __future__ import annotations

from contextlib import contextmanager
from datetime import timedelta
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Event, Thread
from time import monotonic, sleep

from atlaspm.research.training_registry import canonical, local_path


def validate_parallelism(spec, device, batch_size):
    if not isinstance(spec, dict) or set(spec) != {"workers", "cuda_memory_mib", "timeout_seconds"}:
        raise ValueError("PARALLEL_RESOURCE_FIELDS")
    workers, memory, timeout = spec["workers"], spec["cuda_memory_mib"], spec["timeout_seconds"]
    if (device not in ("cpu", "cuda") or type(workers) is not int or not 1 <= workers <= 8
            or type(batch_size) is not int or not workers <= batch_size <= 8192):
        raise ValueError("INVALID_PARALLEL_WORKERS_OR_BATCH")
    if type(timeout) is not int or not 10 <= timeout <= 86400:
        raise ValueError("INVALID_PARALLEL_TIMEOUT")
    if type(memory) is not int or not (memory == 0 if device == "cpu" else 256 <= memory <= 1024*1024):
        raise ValueError("INVALID_PARALLEL_CUDA_BUDGET")


def _environment(device):
    # No broker, reviewer or model-provider secrets in the worker environment.
    allowed = {"PATH", "SYSTEMROOT", "WINDIR", "TEMP", "TMP", "TMPDIR",
               "LD_LIBRARY_PATH", "DYLD_LIBRARY_PATH", "CUDA_VISIBLE_DEVICES"}
    env = {key: value for key, value in os.environ.items() if key.upper() in allowed}
    env.update(OMP_NUM_THREADS="1", MKL_NUM_THREADS="1", OPENBLAS_NUM_THREADS="1",
               NCCL_IB_DISABLE="1", NCCL_SOCKET_IFNAME="=lo", TORCH_NCCL_ASYNC_ERROR_HANDLING="1")
    if device == "cpu":
        env["CUDA_VISIBLE_DEVICES"] = ""
        if sys.platform.startswith("linux"):
            env["GLOO_SOCKET_IFNAME"] = "lo"
        elif sys.platform == "darwin":
            env["GLOO_SOCKET_IFNAME"] = "lo0"
    return env


def _device_telemetry(uuid, stop, readings):
    import math
    gpu = str(uuid)
    if not gpu.startswith("GPU-"):
        gpu = "GPU-" + gpu
    command = ["nvidia-smi", "--id=" + gpu,
               "--query-gpu=utilization.gpu,memory.used", "--format=csv,noheader,nounits"]
    while not stop.is_set():
        try:
            result = subprocess.run(command, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                                    timeout=3, check=True)
            usage, memory = map(float, result.stdout.strip().split(","))
            if 0 <= usage <= 100 and math.isfinite(memory) and memory >= 0:
                readings.append((usage, memory))
        except (ValueError, OSError, subprocess.SubprocessError):
            return
        if stop.wait(.5):
            return


def _distribution(series):
    from math import ceil
    ordered = sorted(series)
    return {**{"p"+str(p): ordered[ceil(len(series)*p/100)-1] for p in (50, 95, 99)},
            "maximum": ordered[-1]}


@contextmanager
def _device(rank, spec, device):
    import torch
    if device == "cpu":
        yield {"device": "cpu"}
        return
    if (not sys.platform.startswith("linux") or not torch.cuda.is_available()
            or not torch.distributed.is_nccl_available() or torch.cuda.device_count() != spec["workers"]):
        raise ValueError("PARALLEL_CUDA_TOPOLOGY_UNAVAILABLE")
    import fcntl
    props = torch.cuda.get_device_properties(rank)
    uuid = getattr(props, "uuid", None)
    if not uuid:
        raise ValueError("PARALLEL_GPU_DEVICE_ID_REQUIRED")
    token = hashlib.sha256(str(uuid).encode()).hexdigest()
    lock = Path("local_data") / ("gpu-" + token + ".lock")
    fd = os.open(lock, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "rb+") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise ValueError("PARALLEL_GPU_BUSY") from exc
        torch.cuda.set_device(rank)
        free, total = torch.cuda.mem_get_info(rank)
        limit = spec["cuda_memory_mib"] * 1024**2
        if limit > free or limit > total:
            raise ValueError("PARALLEL_GPU_MEMORY_UNAVAILABLE")
        torch.cuda.memory.set_per_process_memory_fraction(limit / total, rank)
        yield {"device": props.name, "allocator_limit_bytes": limit, "initial_free_bytes": free,
               "total_bytes": total, "compute_capability": [props.major, props.minor],
               "cuda_build": torch.version.cuda, "uuid": str(uuid)}


def _checkpoint(options):
    if options is None:
        return None
    from atlaspm.research.training_checkpoint import FoldStore, EpochStore
    return EpochStore(FoldStore.reopen(options["path"], options["run_id"]), options["fold"], options["model"])


def _run_rank(root, rank):
    import numpy as np
    import torch
    import torch.distributed as dist
    from atlaspm.research.training_sequence import fit_sequence

    job = json.loads((root / "job.json").read_text(encoding="utf8"))
    device = job["device"]
    spec = job["parallelism"]
    validate_parallelism(spec, device, job["batch_size"])
    workers = spec["workers"]
    backend = "nccl" if device == "cuda" else "gloo"
    timeout = timedelta(seconds=spec["timeout_seconds"])
    torch.set_num_threads(1)
    with _device(rank, spec, device) as info:
        store = dist.FileStore(str(root / "rendezvous"), workers)
        dist.init_process_group(backend, store=store, rank=rank, world_size=workers, timeout=timeout)
        try:
            arrays = [np.load(root / (key + ".npy"), mmap_mode="c", allow_pickle=False)
                      for key in ("train", "y", "test")]
            weights = {}
            samples = []
            stop = Event()
            if device == "cuda":
                monitor = Thread(target=_device_telemetry, args=(info.pop("uuid"), stop, samples), daemon=True)
                monitor.start()
            start = monotonic()
            try:
                values, settings = fit_sequence(
                    job["name"], *arrays, job["seed"], epochs=job["epochs"], device=device,
                    batch_size=job["batch_size"], mixed_precision=job["mixed_precision"],
                    capture_weights=weights.update if rank == 0 else None,
                    epoch_store=_checkpoint(job["checkpoint"]), _group=True,
                )
                if device == "cuda":
                    torch.cuda.synchronize()
                elapsed = monotonic() - start
            finally:
                if device == "cuda":
                    stop.set()
                    monitor.join(timeout=4)
            if device == "cuda":
                info["device_samples"] = len(samples)
                if samples:
                    info["device_utilization_percent"] = _distribution([s[0] for s in samples])
                    info["device_memory_used_mib"] = _distribution([s[1] for s in samples])
            info.update(rank=rank, backend=backend, elapsed_seconds=elapsed,
                        training_rows=settings.pop("rank_training_rows"),
                        prediction_rows=settings.pop("rank_prediction_rows"),
                        peak_allocated_bytes=settings["peak_cuda_allocated_bytes"])
            (root / f"rank-{rank}.json").write_text(canonical(info), encoding="utf8")
            if rank == 0:
                np.save(root / "output.npy", values, allow_pickle=False)
                (root / "model.json").write_text(canonical([weights, settings]), encoding="utf8")
            dist.barrier()
        finally:
            dist.destroy_process_group()


def _worker():
    # Child-only entry point, with no untrusted dataset parsing or registry admission.
    # The parent keeps its pipe open until all ranks exit. A hard crash must
    # stop workers even when Python teardown and supervisor cleanup never run.
    def watch_coordinator():
        try:
            os.read(0, 1)
        finally:
            os._exit(3)
    Thread(target=watch_coordinator, daemon=True).start()
    root, rank = Path(sys.argv[2]), int(sys.argv[3])
    try:
        _run_rank(root, rank)
    except Exception as exc:
        from re import fullmatch
        error = str(exc) if isinstance(exc, ValueError) and fullmatch(r"[A-Z_0-9]+", str(exc)) else type(exc).__name__
        (root / f"error-{rank}").write_text(error, encoding="utf8")
        raise


def _supervise(root, spec, device, admission_guard):
    code = ("import sys; sys.path.insert(0,sys.argv[1]); "
            "from atlaspm.research.training_distributed import _worker; _worker()")
    deadline = monotonic() + spec["timeout_seconds"]
    next_guard = monotonic() + 5.
    processes = []
    try:
        for rank in range(spec["workers"]):
            processes.append(subprocess.Popen(
                [sys.executable, "-I", "-c", code, str(Path(__file__).resolve().parents[2]),
                 str(root), str(rank)], env=_environment(device), stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL))
        while True:
            statuses = [p.poll() for p in processes]
            for rank, status in enumerate(statuses):
                if status not in (None, 0):
                    error = root / f"error-{rank}"
                    reason = error.read_text(encoding="utf8") if error.is_file() else "EXIT_"+str(status)
                    raise ValueError(f"PARALLEL_WORKER_FAILED:{rank}:{reason}")
            if None not in statuses:
                break
            if monotonic() >= deadline:
                raise ValueError("PARALLEL_DEADLINE_EXCEEDED")
            if admission_guard and monotonic() >= next_guard:
                admission_guard()
                next_guard = monotonic() + 5.
            sleep(.05)
    finally:
        for process in processes:
            if process.poll() is None:
                process.kill()
        for process in processes:
            process.wait()
            process.stdin.close()


def fit_parallel(name, train, y, test, seed, *, epochs, device, batch_size, mixed_precision,
                 capture_weights, epoch_store, parallelism, admission_guard=None):
    """Run one fold with a single checkpoint writer and a bounded process lifetime."""
    import numpy as np
    validate_parallelism(parallelism, device, batch_size)
    checkpoint = None
    if epoch_store is not None:
        checkpoint = dict(path=str(epoch_store.store.path), run_id=epoch_store.store.run_id,
                          fold=epoch_store.fold, model=epoch_store.model)
    job = dict(name=name, seed=seed, epochs=epochs, batch_size=batch_size, device=device,
               mixed_precision=mixed_precision, parallelism=parallelism, checkpoint=checkpoint)
    private = local_path("local_data/folds.sqlite3").parent
    private.mkdir(exist_ok=True)
    arrays = {"train": train, "y": y, "test": test}
    if shutil.disk_usage(private).free < sum(a.nbytes for a in arrays.values()) + 16*1024**2:
        raise ValueError("INSUFFICIENT_WORKER_DISK")
    with TemporaryDirectory(dir=private, prefix="atlaspm-ranks-") as tmp:
        root = Path(tmp)
        for key, data in arrays.items():
            np.save(root / (key + ".npy"), data, allow_pickle=False)
        (root / "job.json").write_text(canonical(job), encoding="utf8")
        _supervise(root, parallelism, device, admission_guard)
        values = np.load(root / "output.npy", allow_pickle=False)
        weights, settings = json.loads((root / "model.json").read_text(encoding="utf8"))
        ranks = [json.loads((root / f"rank-{i}.json").read_text(encoding="utf8"))
                 for i in range(parallelism["workers"])]
        if (values.shape != (len(test),) or not np.isfinite(values).all()
                or sum(r["training_rows"] for r in ranks) != len(train)*(epochs-settings["resumed_epochs"])
                or sum(r["prediction_rows"] for r in ranks) != len(test)):
            raise ValueError("PARALLEL_FOLD_COVERAGE_FAILURE")
        if capture_weights is not None:
            capture_weights(weights)
        return values, {**settings, "parallelism": parallelism, "ranks": ranks}


def verify(*, device, workers, cuda_memory_mib, timeout_seconds, model="gru", expected_device=None):
    """Exercise a complete numerical fold, reload the model and resume from storage."""
    import platform
    import numpy as np
    import torch
    from atlaspm.research.training_artifacts import ModelArtifacts, predict_snapshot
    from atlaspm.research.training_benchmark import sessions
    from atlaspm.research.training_engine import train

    spec = dict(workers=workers, cuda_memory_mib=cuda_memory_mib, timeout_seconds=timeout_seconds)
    validate_parallelism(spec, device, 64)
    if expected_device and device != "cuda":
        raise ValueError("CUDA_DEVICE_CHECK_REQUIRES_CUDA")
    if device == "cuda" and (not torch.cuda.is_available() or not torch.distributed.is_nccl_available()
                             or torch.cuda.device_count() != workers):
        raise ValueError("PARALLEL_CUDA_TOPOLOGY_UNAVAILABLE")
    if expected_device and any(expected_device.casefold() not in torch.cuda.get_device_name(i).casefold()
                               for i in range(workers)):
        raise ValueError("UNEXPECTED_GPU_TYPE")
    private = local_path("local_data/folds.sqlite3").parent
    private.mkdir(exist_ok=True)
    with TemporaryDirectory(dir=private, prefix="atlaspm-verify-") as tmp:
        dataset = dict(mode="synthetic", synthetic_fixture=True, feature_names=["momentum", "variation"],
                       sessions=list(sessions(48, 65)))
        artifact = Path(tmp) / "models.sqlite3"
        config = dict(models=[model], horizon=1, sequence_length=8, sequence_epochs=3,
                      minimum_train_sessions=20, test_sessions=64, parallelism=spec, device=device,
                      batch_size=64, model_artifact_path=str(artifact), epoch_checkpoint=True,
                      checkpoint_path=str(Path(tmp)/"checkpoint.sqlite3"))
        start = monotonic()
        result = train(dataset, **config)
        elapsed = monotonic()-start
        cached = train(dataset, **config)
        if cached["resumed_folds"] != len(result["folds"]) or cached["predictions"] != result["predictions"]:
            raise ValueError("PARALLEL_RELOAD_FAILURE")
        fold = result["folds"][0]
        ranks = fold["model_settings"][model]["ranks"]
        if device == "cuda" and any(row.get("device_samples", 0) < 1 for row in ranks):
            raise ValueError("PARALLEL_GPU_METRICS_REQUIRED")
        record = ModelArtifacts(artifact).load(fold["model_artifact_ids"][model])
        stop = next(i for i, row in enumerate(dataset["sessions"], 1) if row["date"] == fold["test_start"])
        reloaded = predict_snapshot(record, {**dataset, "sessions": dataset["sessions"][stop-8:stop]})
        targets = {row["security_id"]: row["prediction"] for row in result["predictions"][model]
                   if row["date"] == fold["test_start"]}
        predictions = {row["security_id"]: row["prediction"] for row in reloaded["predictions"]}
        if set(predictions) != set(targets) or not np.allclose(
                list(targets.values()), [predictions[k] for k in targets], rtol=1e-4, atol=1e-7):
            raise ValueError("PARALLEL_SNAPSHOT_MISMATCH")
        return dict(status="SYNTHETIC_DISTRIBUTED_VERIFIED", synthetic_fixture=True, torch=str(torch.__version__),
                    os=platform.system(), architecture=platform.machine(), python=platform.python_version(),
                    model=model, workers=workers, device=device, wall_seconds=elapsed,
                    training_rows=fold["training_rows"], test_rows=fold["test_rows"], epochs=config["sequence_epochs"],
                    training_rows_per_second=fold["training_rows"]*config["sequence_epochs"]/elapsed,
                    ranks=fold["model_settings"][model]["ranks"], resumed_folds=cached["resumed_folds"],
                    reloaded_rows=len(targets), production_approved=False, live_execution_enabled=False)


def main():
    import argparse
    parser = argparse.ArgumentParser(description="Check bounded, single-host sequence training with synthetic data.")
    parser.add_argument("--device", choices=["cuda", "cpu"], required=True)
    parser.add_argument("--workers", type=int, required=True)
    parser.add_argument("--cuda-memory-mib", type=int, default=0)
    parser.add_argument("--timeout-seconds", type=int, default=180)
    parser.add_argument("--expect-device", dest="expected_device")
    parser.add_argument("--model", choices=["gru", "lstm", "transformer"], default="gru")
    args = parser.parse_args()
    try:
        result = verify(**vars(args))
    except (ImportError, ValueError, OSError, RuntimeError) as exc:
        print(canonical({"status": "BLOCKED", "reason": str(exc) if isinstance(exc, ValueError)
                         else type(exc).__name__, "production_approved": False, "live_execution_enabled": False}))
        return 2
    print(canonical(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
