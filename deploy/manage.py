"""Local Docker Compose lifecycle. No remote pushes, service credentials or account permissions."""
import argparse
from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from tempfile import NamedTemporaryFile

ROOT = Path(__file__).resolve().parents[1]
COMPOSE = ROOT / "deploy/compose.yaml"


def run(*cmd, capture=False, image=None, timeout=300):
    environment = dict(os.environ)
    if image:
        environment["ATLASPM_IMAGE"] = image
    result = subprocess.run(cmd, cwd=ROOT, text=True, env=environment, check=True, timeout=timeout,
                            stdout=subprocess.PIPE if capture else sys.stderr)
    return result.stdout.strip() if capture else None


def image_id(tag):
    value = run("docker", "image", "inspect", "--format", "{{.Id}}", tag, capture=True)
    if not re.fullmatch("sha256:[a-f0-9]{64}", value):
        raise ValueError("INVALID_LOCAL_IMAGE")
    return value


def verify(slot):
    if (not isinstance(slot, dict) or set(slot) != {"tag", "id"}
            or not re.fullmatch("atlaspm-runtime:[0-9a-f]{40}", slot["tag"])
            or image_id(slot["tag"]) != slot["id"]):
        raise ValueError("DEPLOYMENT_IMAGE_CHANGED")
    return slot["tag"]


def persist(path, state):
    with NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as f:
        json.dump(state, f, sort_keys=True)
        f.flush()
        os.fsync(f.fileno())
    os.replace(f.name, path)


@contextmanager
def exclusive(path):
    lock = path.with_suffix(".lock")
    with lock.open("x") as f:
        f.write(str(os.getpid()))
    try:
        yield
    finally:
        lock.unlink()


def manage(action, name):
    if not re.fullmatch("[a-z][a-z0-9-]{0,35}", name):
        raise ValueError("INVALID_DEPLOYMENT_NAME")
    from_path = ROOT / "local_data" / "deploy" / (name + ".json")
    if from_path.resolve() != from_path:
        raise ValueError("DEPLOYMENT_STATE_REDIRECTED")
    from_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    base = ("docker", "compose", "--env-file", os.devnull, "-p", "atlaspm-" + name, "-f", str(COMPOSE))

    def compose(slot, *args, capture=False):
        return run(*base, *args, image=verify(slot), capture=capture)

    with exclusive(from_path):
        state = json.loads(from_path.read_text()) if from_path.is_file() else {}
        old = state.get("current")
        if action in {"install", "upgrade", "rollback"}:
            if bool(old) == (action == "install"):
                raise ValueError("INSTALLATION_STATE_CONFLICT")
            if old:
                verify(old)
            if action == "rollback":
                target = state.get("previous")
                if not target:
                    raise ValueError("NO_PRIOR_RELEASE")
                verify(target)
            else:
                revision = run("git", "rev-parse", "HEAD", capture=True)
                if not re.fullmatch("[a-f0-9]{40}", revision) or run(
                        "git", "status", "--porcelain", "--untracked-files=normal", capture=True):
                    raise ValueError("CLEAN_GIT_TREE_REQUIRED")
                tag = "atlaspm-runtime:" + revision
                if old and tag == old["tag"]:
                    raise ValueError("ALREADY_ON_THIS_REVISION")
                # Only Git-tracked files reach the builder. No .env, local data or build caches.
                import tempfile
                with tempfile.TemporaryDirectory() as folder:
                    archive = Path(folder) / "context.tar"
                    run("git", "archive", "--format=tar", "-o", str(archive), revision, "--",
                        "pyproject.toml", "uv.lock", "README.md", "LICENSE", "src/atlaspm", "deploy/Dockerfile",
                        "deploy/health.py", ".dockerignore")
                    with archive.open("rb") as context:
                        subprocess.run(["docker", "build", "--build-arg", "REVISION=" + revision,
                                        "-t", tag, "-f", "deploy/Dockerfile", "-"], stdin=context,
                                       stdout=sys.stderr, check=True, timeout=1200, cwd=ROOT)
                target = {"tag": tag, "id": image_id(tag)}
            # Isolated disposable volume. Never migrate a running instance as a smoke test.
            run("docker", "run", "--rm", "--network=none", "--read-only", "--tmpfs",
                "/state/local_data:uid=10001,gid=10001,mode=0700", "--tmpfs", "/tmp",
                "--cap-drop=ALL", target["id"], "setup")
            if old:
                status = json.loads(compose(old, "run", "--rm", "--no-deps", "worker", "status", capture=True))
                if status["status"] != "STOPPED" or not status["queue"]["operator_paused"]:
                    raise ValueError("STOP_BEFORE_VERSION_CHANGE")
            else:
                compose(target, "run", "--rm", "--no-deps", "worker", "setup")
            compose(target, "run", "--rm", "--no-deps", "worker", "doctor")
            state = {"current": target, "previous": old}
            persist(from_path, state)
        elif action == "start":
            compose(old, "up", "-d", "--wait", "--wait-timeout", "120", "worker")
        elif action == "stop":
            compose(old, "run", "--rm", "--no-deps", "worker", "stop")
            compose(old, "wait", "worker")
        elif action in {"pause", "resume", "status", "doctor"}:
            return json.loads(compose(old, "run", "--rm", "--no-deps", "worker", action, capture=True))
        else:
            raise ValueError("UNSUPPORTED_DEPLOYMENT_ACTION")
        return {"operation": action, "name": name, "image": state["current"], "live_execution_enabled": False}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("install", "start", "status", "doctor", "stop", "pause", "resume",
                                           "upgrade", "rollback"))
    parser.add_argument("--name", required=True, help="Distinct project name and state volume per environment")
    args = parser.parse_args()
    try:
        print(json.dumps(manage(args.action, args.name)))
    except (ValueError, OSError, subprocess.SubprocessError, KeyError) as exc:
        print(json.dumps({"operation": args.action, "status": "FAILED", "reason": str(exc) if isinstance(
            exc, ValueError) and re.fullmatch("[A-Z_]+", str(exc)) else type(exc).__name__}), file=sys.stderr)
        raise SystemExit(1)
