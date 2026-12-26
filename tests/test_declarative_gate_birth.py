from __future__ import annotations

import os
import re
import socket
import subprocess
import sys
import time
from pathlib import Path

import httpx
import pytest

import sp


def _gate_init(
    data_dir: Path,
    *,
    env: dict[str, str] | None = None,
    credential_env: str | None = None,
) -> subprocess.CompletedProcess[str]:
    command = [
        sys.executable,
        "-m",
        "sp.gate",
        "init",
        "--data-dir",
        str(data_dir),
        "--operator",
        "release-operator",
    ]
    if credential_env is not None:
        command.extend(["--credential-env", credential_env])
    process_env = os.environ.copy()
    if credential_env is not None and credential_env not in (env or {}):
        process_env.pop(credential_env, None)
    process_env.update(env or {})
    return subprocess.run(
        command,
        capture_output=True,
        text=True,
        env=process_env,
        check=False,
    )


def _free_port() -> int:
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        return int(listener.getsockname()[1])


def _start_gate(data_dir: Path) -> tuple[subprocess.Popen[str], str]:
    port = _free_port()
    process = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "sp.gate",
            "serve",
            "--data-dir",
            str(data_dir),
            "--port",
            str(port),
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    url = f"http://127.0.0.1:{port}"
    deadline = time.monotonic() + 120
    while time.monotonic() < deadline:
        if process.poll() is not None:
            output = process.stdout.read() if process.stdout else ""
            raise AssertionError(f"Gate exited during startup:\n{output}")
        try:
            if httpx.get(f"{url}/health", timeout=0.2).is_success:
                return process, url
        except httpx.HTTPError:
            time.sleep(0.05)
    process.terminate()
    process.wait(timeout=10)
    raise AssertionError(f"Gate did not start: {url}")


def test_generated_init_keeps_the_once_delivered_receipt_boundary(
    tmp_path: Path,
) -> None:
    result = _gate_init(tmp_path / "generated")

    assert result.returncode == 0, result.stderr
    assert re.fullmatch(
        r"actor: sp://actor/[0-9a-f]{32} \(release-operator\)\n"
        r"api key \(shown once, store it yourself\): "
        r"sp_ak_[A-Za-z0-9_-]{43}\n",
        result.stdout,
    )


@pytest.mark.parametrize(
    ("environment", "variable"),
    [
        ({}, "SP_PREPROVISIONED_OPERATOR_KEY_MISSING"),
        ({"SP_PREPROVISIONED_OPERATOR_KEY": "sp_ak_too-short"}, "SP_PREPROVISIONED_OPERATOR_KEY"),
    ],
)
def test_missing_or_malformed_supplied_credential_refuses_before_birth(
    tmp_path: Path,
    environment: dict[str, str],
    variable: str,
) -> None:
    data_dir = tmp_path / "refused"
    result = _gate_init(
        data_dir,
        env=environment,
        credential_env=variable,
    )

    assert result.returncode != 0
    assert "sp_ak_too-short" not in result.stdout + result.stderr
    assert not data_dir.exists()


@pytest.mark.acceptance
def test_supplied_credential_is_silent_and_authenticates_through_physical_gate(
    tmp_path: Path,
) -> None:
    data_dir = tmp_path / "declarative"
    secret = "sp_ak_" + "A" * 43
    variable = "SP_PREPROVISIONED_OPERATOR_KEY"
    result = _gate_init(
        data_dir,
        env={variable: secret},
        credential_env=variable,
    )

    assert result.returncode == 0, result.stderr
    assert secret not in result.stdout + result.stderr
    assert re.fullmatch(
        r"actor: sp://actor/[0-9a-f]{32} \(release-operator\)\n",
        result.stdout,
    )
    assert secret.encode() not in (data_dir / "gate.db").read_bytes()

    process, url = _start_gate(data_dir)
    world = sp.connect(url)
    try:
        operator = world.login(sp.Credential(secret))
        assert operator.me.name == "release-operator"
        assert operator.me.channel == "bearer"
    finally:
        world.close()
        process.terminate()
        process.wait(timeout=10)
