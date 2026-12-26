"""What `import sp` is allowed to cost, witnessed in a fresh interpreter.

Reading a prompt costs one command, so `import sp` — and therefore every CLI
verb — must not drag the telemetry stack. Only a caller that actually stamps
or reads traces pays for phoenix, the agents SDK and the OTel SDK; they arrive
with `sp.PhoenixBridge`, which stays a working public name (lazily served by
`sp.__getattr__`). The witness runs in a subprocess because `sys.modules` in
the test process is already polluted by every other test — acceptance-marked,
matching this repo's marker taxonomy for a subprocess witness.
"""

from __future__ import annotations

import subprocess
import sys

import pytest

HEAVY = ("phoenix", "agents", "opentelemetry.sdk")


@pytest.mark.acceptance
def test_importing_sp_does_not_import_the_telemetry_stack() -> None:
    """`import sp` leaves phoenix, the agents SDK and the OTel SDK unloaded."""
    finished = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sp, sys, json;"
            f"print(json.dumps([name for name in {HEAVY!r} if name in sys.modules]))",
        ],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert finished.returncode == 0, finished.stderr
    assert finished.stdout.strip() == "[]", (
        f"import sp eagerly loaded {finished.stdout.strip()}; keep the "
        "telemetry stack behind sp.__getattr__ / a function-local import"
    )


@pytest.mark.acceptance
def test_the_phoenix_bridge_is_still_a_public_sp_name() -> None:
    """`sp.PhoenixBridge` resolves the class, loading the stack on that touch."""
    finished = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sp, sys;"
            "from sp import PhoenixBridge;"
            "assert PhoenixBridge is sp.PhoenixBridge;"
            "assert PhoenixBridge.__module__ == 'sp.bridge';"
            "assert 'phoenix' in sys.modules;"
            "print('ok')",
        ],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert finished.returncode == 0, finished.stderr
    assert finished.stdout.strip() == "ok"
