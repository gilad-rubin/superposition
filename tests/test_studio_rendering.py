"""Browser-level Studio behavior over the deterministic seeded dev world."""

from __future__ import annotations

import os
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path

import httpx
import pytest

from studio.dev.seed import DEFAULT_DATA_DIR

pytestmark = pytest.mark.acceptance

REPO_ROOT = Path(__file__).resolve().parents[1]


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def test_seeded_instance_columns_render_current_version_state(
    tmp_path: Path,
) -> None:
    """Compare actual card DOM to the resolved record, not to a screenshot."""
    subprocess.run(
        ["npm", "run", "build"],
        cwd=REPO_ROOT / "studio",
        check=True,
        capture_output=True,
        text=True,
    )
    data_dir = DEFAULT_DATA_DIR / f"pytest-{tmp_path.name}"
    port = _free_port()
    process = subprocess.Popen(
        [
            sys.executable,
            "studio/dev/seed.py",
            "--data-dir",
            str(data_dir),
            "--port",
            str(port),
        ],
        cwd=REPO_ROOT,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    base = f"http://127.0.0.1:{port}"
    try:
        deadline = time.monotonic() + 45
        while time.monotonic() < deadline:
            try:
                if httpx.get(f"{base}/gate/health", timeout=0.3).is_success:
                    break
            except httpx.HTTPError:
                time.sleep(0.05)
        else:
            raise AssertionError("seeded Studio server did not become healthy")

        # Health precedes seeding. Do not let the browser take a truthful empty
        # snapshot before the deterministic fixtures are complete: the
        # two-document KB (T1) and the shipped demo-prod deployment (T2's
        # LAST seeding beat). The dev-only entry door mints a canonical
        # one-time link and redirects through it; no raw key or pasted token
        # enters the browser. Health up means init ran, so Maya exists.
        probe = httpx.Client(base_url=f"{base}/gate", timeout=0.5)
        root = probe.get(f"{base}/", follow_redirects=False)
        assert root.status_code == 303
        assert root.headers["location"] == "/gate/dev-login"
        assert root.headers["cache-control"] == "no-store"
        entry = probe.get(f"{base}{root.headers['location']}", follow_redirects=False)
        assert entry.status_code == 303
        assert entry.headers["location"].startswith("/gate/session/login?")
        assert "next=%2F%3Fstudio-dev%3D1" in entry.headers["location"]
        assert entry.headers["cache-control"] == "no-store"
        login = probe.get(
            f"{base}{entry.headers['location']}", follow_redirects=False
        )
        assert login.status_code == 303
        me = probe.get("/session/me")
        assert me.status_code == 200
        assert me.json()["actor"]["name"] == "maya"
        assert me.json()["channel"] == "session"
        deadline = time.monotonic() + 90
        while time.monotonic() < deadline:
            documents = probe.get(
                "/resolve", params={"identifier": "knowledge-base/handbook-kb"}
            )
            shipped = probe.get("/resolve", params={"identifier": "demo-prod"})
            pending = probe.get("/pending")
            if (
                documents.is_success
                and documents.json()["state"].get("documents") == 2
                and shipped.is_success
                and pending.is_success
                and any(
                    item["kind"] == "deployments.set-live"
                    for item in pending.json()
                )
            ):
                break
            time.sleep(0.1)
        else:
            raise AssertionError("the seeded T2 world did not become ready")
        probe.close()

        environment = {
            **os.environ,
            "STUDIO_TEST_BASE": base,
            "STUDIO_TEST_DATA_DIR": str(data_dir),
        }
        result = subprocess.run(
            [
                "node",
                "--test",
                # one browser session at a time — the standing rule (a shared
                # seeded server + concurrent Chromium sessions flakes).
                "--test-concurrency=1",
                "dev/rendered-columns.test.mjs",
                "dev/rendered-t2.test.mjs",
            ],
            cwd=REPO_ROOT / "studio",
            env=environment,
            capture_output=True,
            text=True,
            timeout=180,
        )
        assert result.returncode == 0, result.stdout + result.stderr
    finally:
        process.terminate()
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=10)
        shutil.rmtree(data_dir, ignore_errors=True)
