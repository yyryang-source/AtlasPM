"""Verify locked package provenance, scan a tracked snapshot and check exact PyPI versions."""
import argparse
from datetime import UTC, datetime
from hashlib import sha256
import json
from pathlib import Path
import subprocess
import tarfile
import tempfile
import tomllib
from urllib.request import Request, urlopen

from verify_locked_install import verify_lock


def query_osv(records):
    # Send only public dependency coordinates. No private package names, code, paths or tokens.
    queries = [{"package": {"ecosystem": "PyPI", "name": name}, "version": version}
               for name, version in records]
    findings = {}
    while queries:
        request = Request("https://api.osv.dev/v1/querybatch", data=json.dumps({"queries": queries}).encode(),
                          headers={"Content-Type": "application/json", "User-Agent": "atlaspm-release-scan"})
        with urlopen(request, timeout=30) as response:
            if response.url != request.full_url:
                raise ValueError("OSV_UNEXPECTED_RESPONSE")
            raw = response.read(4 * 1024**2 + 1)
        if len(raw) > 4 * 1024**2:
            raise ValueError("OSV_RESPONSE_LIMIT")
        batch = json.loads(raw)["results"]
        follow = []
        for query, row in zip(queries, batch, strict=True):
            if not isinstance(row, dict) or set(row) - {"vulns", "next_page_token"}:
                raise ValueError("OSV_RESPONSE_SCHEMA")
            for item in row.get("vulns", []):
                key = query["package"]["name"] + "==" + query["version"]
                findings.setdefault(key, []).append(item["id"])
            if row.get("next_page_token"):
                if query.get("page_token") == row["next_page_token"]:
                    raise ValueError("OSV_PAGINATION_STALLED")
                follow.append({**query, "page_token": row["next_page_token"]})
        queries = follow
    return findings


def scan(revision, binary, online):
    root = Path(__file__).resolve().parents[2]
    def git(*args):
        return subprocess.check_output(["git", *args], cwd=root)
    commit = git("rev-parse", "--verify", "--end-of-options", revision + "^{commit}").decode().strip()
    raw = git("show", commit + ":uv.lock")
    lock = tomllib.loads(raw.decode())
    verify_lock(lock)
    records = sorted({(p["name"], p["version"].split("+", 1)[0]) for p in lock["package"]
                      if p["name"] != "atlaspm" and "registry" in p["source"]})
    with tempfile.TemporaryDirectory() as work:
        archive = Path(work) / "snapshot.tar"
        source = Path(work) / "snapshot"
        source.mkdir()
        subprocess.run(["git", "archive", "--format=tar", "-o", str(archive), commit], cwd=root, check=True)
        with tarfile.open(archive) as contents:
            if any(not (item.isfile() or item.isdir()) for item in contents):
                raise ValueError("UNSUPPORTED_SOURCE_ENTRY")
            contents.extractall(path=source, filter="data")
        subprocess.run([binary, "dir", "--redact", "--no-banner", str(source)], check=True, timeout=120)
    issues = query_osv(records) if online else None
    result = {"commit": commit, "observed_at": datetime.now(UTC).isoformat(),
              "uv_lock_sha256": sha256(raw).hexdigest(), "unique_pypi_versions": len(records),
              "snapshot_secret_scan": "PASS", "osv_advisories": issues, "security_validated": False}
    print(json.dumps(result, indent=2))
    return int(bool(issues))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--revision", default="HEAD")
    parser.add_argument("--gitleaks", default="gitleaks")
    parser.add_argument("--osv", action="store_true")
    args = parser.parse_args()
    raise SystemExit(scan(args.revision, args.gitleaks, args.osv))
