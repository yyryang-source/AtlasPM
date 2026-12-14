"""Verify an all-extras locked installation using only disposable offline work."""
from importlib import metadata
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit
import json
import os
import platform
import re
import subprocess
import sys
import tomllib


ROOT = Path(__file__).resolve().parents[2]
TARGETS = {("linux", "x86_64"), ("win32", "AMD64"), ("darwin", "arm64")}
REGISTRIES = {"https://pypi.org/simple", "https://download.pytorch.org/whl/cpu"}
ARTIFACT_HOSTS = {"files.pythonhosted.org", "download.pytorch.org", "download-r2.pytorch.org"}

# Each subprocess starts with -I in a fresh directory. Deny Python socket
# connections before importing any dependency or running any production command.
GUARD = """
import socket
def denied(*args, **kwargs):
    raise RuntimeError('LOCK_ACCEPTANCE_NETWORK_FORBIDDEN')
class OfflineSocket(socket.socket):
    connect = denied
    connect_ex = denied
socket.socket = OfflineSocket
socket.create_connection = denied
socket.getaddrinfo = denied
"""


def verify_lock(lock):
    """Fail on external local paths, unapproved indexes, or unhashed artifacts."""
    versions = {}
    for package in lock["package"]:
        name = package["name"]
        versions.setdefault(name, set()).add(package["version"])
        source = package["source"]
        if name == "atlaspm":
            if source != {"editable": "."}:
                raise ValueError("LOCK_PROJECT_MUST_BE_RELATIVE")
            continue
        if set(source) != {"registry"} or source["registry"] not in REGISTRIES:
            raise ValueError("LOCK_EXTERNAL_SOURCE_FORBIDDEN")
        artifacts = package.get("wheels", []) + ([package["sdist"]] if "sdist" in package else [])
        if not artifacts:
            raise ValueError("LOCK_ARTIFACT_REQUIRED")
        for artifact in artifacts:
            parsed = urlsplit(artifact["url"])
            if (parsed.scheme != "https" or parsed.hostname not in ARTIFACT_HOSTS
                    or parsed.username or parsed.password):
                raise ValueError("LOCK_ARTIFACT_URL_FORBIDDEN")
            if not re.fullmatch(r"sha256:[0-9a-f]{64}", artifact.get("hash", "")):
                raise ValueError("LOCK_ARTIFACT_HASH_REQUIRED")
    return versions


def main():
    if (sys.platform, platform.machine()) not in TARGETS or not (3, 12) <= sys.version_info[:2] < (3, 15):
        raise RuntimeError("OUTSIDE_LOCK_RELEASE_MATRIX")
    if platform.python_implementation() != "CPython":
        raise RuntimeError("LOCK_REQUIRES_CPYTHON")
    versions = verify_lock(tomllib.loads((ROOT / "uv.lock").read_text(encoding="utf-8")))
    installed = {}
    for distribution in metadata.distributions():
        name = re.sub(r"[-_.]+", "-", distribution.metadata["Name"]).lower()
        # The environment may contain bootstrap pip; it is not a runtime dependency.
        if name == "pip":
            continue
        if distribution.version not in versions.get(name, set()):
            raise RuntimeError(f"INSTALLED_VERSION_OUTSIDE_LOCK:{name}")
        installed[name] = distribution.version
    env = {k: v for k, v in os.environ.items() if k not in {"PYTHONPATH", "PYTHONHOME"}}
    env.update(OMP_NUM_THREADS="1", OPENBLAS_NUM_THREADS="1", MKL_NUM_THREADS="1",
               HF_HUB_OFFLINE="1", AWS_EC2_METADATA_DISABLED="true")
    with TemporaryDirectory(prefix="atlaspm-locked-install-") as tmp:
        def run(code, *args):
            result = subprocess.run([sys.executable, "-I", "-c", GUARD + code, *args],
                                    cwd=tmp, env=env, capture_output=True, text=True,
                                    encoding="utf-8", timeout=180, check=True)
            return json.loads(result.stdout)

        probe = run("""
import importlib, json
from pathlib import Path
import atlaspm
modules = ('yfinance', 'pandas_market_calendars', 'lightgbm', 'numpy', 'pyarrow',
           'pypdf', 'torch', 'sklearn', 'xgboost', 'catboost', 'scipy', 'duckdb',
           'boto3', 'huggingface_hub', 'streamlit')
for name in modules:
    importlib.import_module(name)
import numpy, torch, duckdb, pyarrow
torch.set_num_threads(1)
assert float(torch.tensor([1., 2.]).sum()) == 3.
assert numpy.dot([1., 2.], [1., 2.]) == 5.
assert pyarrow.table({'value': [1, 2]}).num_rows == 2
with duckdb.connect(':memory:') as connection:
    assert connection.execute('select 42').fetchone() == (42,)
print(json.dumps({'location': str(Path(atlaspm.__file__).resolve()),
                  'imports': len(modules), 'torch_cuda': torch.version.cuda}))
""")
        if Path(probe["location"]).is_relative_to(ROOT / "src"):
            raise RuntimeError("LOCK_INSTALL_MUST_BE_NONEDITABLE")
        if probe["torch_cuda"] is not None:
            raise RuntimeError("LOCK_ACCEPTANCE_REQUIRES_CPU_TORCH")
        def cli(*args):
            return run("\nimport runpy, sys\nsys.argv = ['atlaspm', *sys.argv[1:]]\n"
                       "runpy.run_module('atlaspm.cli', run_name='__main__')\n", *args)

        setup = cli("system", "setup")
        doctor = cli("system", "doctor")
        offline = cli("system", "offline")
        train = cli("system", "train", "--synthetic")
        backtest = cli("system", "backtest", "--synthetic")
        paper = cli("system", "paper", "--synthetic")
        checks = {
            "setup": setup["status"] == "LOCAL_SETUP_COMPLETE",
            "doctor": doctor["status"] == "LOCAL_CONFIGURATION_CHECK_PASS" and not doctor["network_calls"],
            "offline": offline["status"] == "OFFLINE_FIXTURE_PASS" and all(offline["checks"].values()),
            "train": train["decision"] == "SYNTHETIC_TRAINED_EVENT_TO_FEEDBACK_COMPLETE",
            "backtest": backtest["status"] == "SYNTHETIC_BACKTEST_COMPLETE",
            "paper": paper["decision"] == "SYNTHETIC_EVENT_TO_FLAT_COMPLETE",
        }
        if not all(checks.values()):
            raise RuntimeError(f"LOCKED_INSTALL_ACCEPTANCE_FAILED:{checks}")
    print(json.dumps({"status": "LOCKED_INSTALLED_LIFECYCLE_PASS", "checks": checks,
                      "python": platform.python_version(), "platform": sys.platform,
                      "machine": platform.machine(), "dependency_imports": probe["imports"],
                      "installed_versions": dict(sorted(installed.items())),
                      "synthetic_only": True, "network_calls_permitted": False,
                      "live_execution_enabled": False}, sort_keys=True))


if __name__ == "__main__":
    main()
