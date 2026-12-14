"""Build a local, isolated CUDA training image from approved wheels and verify it.

No mutable base tags, registry publishing, signing, account access or live data.
Run from a trusted build host with the approved base already in its Docker store.
"""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import re
import shutil
import subprocess
from tempfile import TemporaryDirectory


BASE = re.compile(r"nvcr\.io/nvidia/(?:pytorch|cuda)@sha256:[a-f0-9]{64}")
WHEEL = re.compile(r"([a-zA-Z0-9_.]+)-[a-zA-Z0-9_.+-]+\.whl")
IMAGE_ID = re.compile(r"sha256:[a-f0-9]{64}")


def _checksum(path):
    with path.open("rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()


def prepare_context(wheelhouse, sha256, base, context):
    """Only copy the explicit manifest's regular wheels, rehash the staged bytes."""
    manifest = wheelhouse / "SHA256SUMS"
    if not BASE.fullmatch(base):
        raise ValueError("GPU_BASE_REQUIRES_IMMUTABLE_NVIDIA_DIGEST")
    if (wheelhouse.is_symlink() or manifest.is_symlink() or not manifest.is_file()
            or not 1 <= manifest.stat().st_size <= 256*1024):
        raise ValueError("INVALID_GPU_MANIFEST")
    raw = manifest.read_bytes()
    if hashlib.sha256(raw).hexdigest() != sha256:
        raise ValueError("GPU_MANIFEST_NOT_APPROVED")
    requirements = []
    packages = {}
    wheels = context / "wheels"
    wheels.mkdir()
    for row in raw.decode("ascii").splitlines():
        checksum, sep, filename = row.partition("  ")
        match = WHEEL.fullmatch(filename)
        if not sep or not match or not re.fullmatch("[0-9a-f]{64}", checksum):
            raise ValueError("GPU_WHEEL_MANIFEST_SYNTAX")
        name = re.sub("[-_.]+", "-", match.group(1)).lower()
        if name in packages or len(packages) >= 512:
            raise ValueError("GPU_WHEEL_SET_AMBIGUOUS")
        source = wheelhouse / filename
        if source.is_symlink() or not source.is_file():
            raise ValueError("GPU_WHEEL_MISSING")
        if _checksum(shutil.copyfile(source, wheels / filename)) != checksum:
            raise ValueError("GPU_WHEEL_HASH_MISMATCH")
        packages[name] = {"filename": filename, "sha256": checksum}
        requirements.append(f"/wheels/{filename} --hash=sha256:{checksum}")
    if not {"atlaspm", "numpy", "torch"} <= set(packages):
        raise ValueError("GPU_TRAINING_STACK_MISSING")
    (context / "requirements.lock").write_text("\n".join(requirements)+"\n", encoding="ascii")
    recipe = f"""FROM {base}
USER 0
COPY wheels /wheels
COPY requirements.lock /requirements.lock
RUN python3 -m venv /opt/atlaspm-gpu && /opt/atlaspm-gpu/bin/python -I -m pip --isolated --disable-pip-version-check install --no-index --no-deps --no-cache-dir --only-binary=:all: --require-hashes -r /requirements.lock && /opt/atlaspm-gpu/bin/python -I -m pip check
LABEL atlaspm.gpu.manifest.sha256="{sha256}"
ENV HOME=/tmp OMP_NUM_THREADS=1 OPENBLAS_NUM_THREADS=1
USER 65532:65532
WORKDIR /tmp
ENTRYPOINT ["/opt/atlaspm-gpu/bin/python", "-I", "-m"]
CMD ["atlaspm.research.training_distributed", "--help"]
"""
    (context / "Dockerfile").write_text(recipe, encoding="ascii")
    return packages


def _docker(*args, timeout=60):
    result = subprocess.run(["docker", *args], stdin=subprocess.DEVNULL, capture_output=True,
                            text=True, timeout=timeout, check=True)
    return result.stdout.strip()


def deploy(*, wheelhouse, manifest_sha256, base_image, devices, cuda_memory_mib, expect_device,
           verify_inputs_only=False):
    numbers = devices.split(",")
    if (not 1 <= len(numbers) <= 8 or len(set(numbers)) != len(numbers)
            or not all(re.fullmatch("0|[1-9][0-9]?", n) for n in numbers)
            or not 256 <= cuda_memory_mib <= 1024**2 or not re.fullmatch("[A-Za-z0-9-]{2,32}", expect_device)):
        raise ValueError("INVALID_DEVICE_SELECTION_OR_BUDGET")
    with TemporaryDirectory(prefix="atlaspm-gpu-build-") as tmp:
        context = Path(tmp)
        packages = prepare_context(wheelhouse, manifest_sha256, base_image, context)
        report = dict(base=base_image, manifest_sha256=manifest_sha256, packages=packages,
                      recipe_sha256=_checksum(context / "Dockerfile"), production_approved=False,
                      live_execution_enabled=False)
        if verify_inputs_only:
            return {**report, "status": "INPUT_HASHES_VERIFIED", "gpu_test_executed": False}
        inspected = json.loads(_docker("image", "inspect", base_image))
        if len(inspected) != 1 or base_image not in (inspected[0].get("RepoDigests") or []):
            raise ValueError("LOCAL_GPU_BASE_DIGEST_MISMATCH")
        # No tags are moved. Use the content ID for the exact subsequent run.
        iid = context / "image.id"
        _docker("build", "--network=none", "--pull=false", "--iidfile", str(iid), str(context), timeout=3600)
        image_id = iid.read_text(encoding="ascii").strip()
        if not IMAGE_ID.fullmatch(image_id):
            raise ValueError("GPU_BUILD_MISSING_IMAGE_ID")
        verified = _docker(
            "run", "--rm", "--pull=never", "--read-only", "--network=none", "--cap-drop=ALL",
            "--security-opt=no-new-privileges", "--user=65532:65532", "--tmpfs=/tmp:rw,size=4g,mode=1777",
            "--pids-limit=2048", "--shm-size=2g", "--cpus=16", "--memory=48g",
            "--gpus", '"device='+devices+'"', "-e", "NVIDIA_DRIVER_CAPABILITIES=compute,utility",
            image_id, "atlaspm.research.training_distributed", "--device", "cuda",
            "--expect-device", expect_device, "--workers", str(len(numbers)),
            "--cuda-memory-mib", str(cuda_memory_mib), "--timeout-seconds", "600", timeout=660)
        check = json.loads(verified)
        if (check.get("status") != "SYNTHETIC_DISTRIBUTED_VERIFIED" or check.get("device") != "cuda"
                or check.get("workers") != len(numbers) or check.get("production_approved") is not False):
            raise ValueError("GPU_VALIDATION_INCOMPLETE")
        return {**report, "status": "ISOLATED_GPU_FIXTURE_PASS", "image_id": image_id,
                "gpu_test_executed": True, "test": check}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--wheelhouse", type=Path, required=True)
    parser.add_argument("--manifest-sha256", required=True)
    parser.add_argument("--base-image", required=True)
    parser.add_argument("--devices", required=True)
    parser.add_argument("--cuda-memory-mib", type=int, required=True)
    parser.add_argument("--expect-device", default="B300")
    parser.add_argument("--verify-inputs-only", action="store_true")
    try:
        result = deploy(**vars(parser.parse_args()))
    except subprocess.CalledProcessError as exc:
        result = {"status": "BLOCKED", "stage": exc.cmd[1], "exit_code": exc.returncode}
        if exc.cmd[1] == "run":
            try:
                reason = json.loads(exc.stdout).get("reason", "")
                if re.fullmatch("[A-Za-z_0-9:]{1,150}", reason):
                    result["reason"] = reason
            except (ValueError, AttributeError):
                pass
    except (OSError, subprocess.TimeoutExpired, ValueError) as exc:
        result = {"status": "BLOCKED", "reason": str(exc) if type(exc) is ValueError else type(exc).__name__}
    print(json.dumps(result, sort_keys=True))
    return 0 if result["status"] != "BLOCKED" else 2


if __name__ == "__main__":
    raise SystemExit(main())
