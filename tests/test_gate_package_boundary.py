"""What `sp.gate` and `sp.store` are allowed to know (#22, ADR 0009).

The package boundary IS the law that keeps authority separable from
execution: "the same FastAPI app ... serve[s] a loopback socket or an
in-process call. In-process, the Host process IS the Gate process — the
package boundary (`sp.gate` imports no engine, no domain package) is what
keeps the law, not the hop."

Two routes used to breach it: `/explore` imported a project's space module
and instantiated it through the engine, and `/chat` executed host code
through an injected door. Both are Host Commands (CONTEXT) and now live in
the Host: the SDK's `RegisteredRunnable.explore` and the Studio dev host
composition's own doors.

The witness runs in a subprocess because `sys.modules` in the test process is
already polluted by every other test — acceptance-marked, matching
`tests/test_import_cost.py`'s marker taxonomy for a subprocess witness.

Falsifier: re-add `from sp.mint import instantiate_reached_parameters` to
`src/sp/store/_instances.py` (or any other reach for an engine/domain entry
point from these packages) and `test_the_gate_packages_reach_for_no_engine`
turns red.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]

#: Loading any of these from `sp.gate` / `sp.store` means the Gate learned
#: what an engine or a domain package is.
FORBIDDEN = ("sp.engine", "hypster", "hypergraph", "projects")

#: The names by which a space is reached and run. None of them may appear in
#: `sp/store/**` or `sp/gate.py` — not even lazily, because a lazy reach is
#: still the Gate deciding to instantiate.
ENGINE_REACHES = (
    "import_module",
    "instantiate_reached_parameters",
    "content_binding_declarations",
)


@pytest.mark.acceptance
def test_importing_the_gate_packages_loads_no_engine_or_project() -> None:
    """`import sp.gate, sp.store` leaves every engine and domain package out."""
    finished = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sp.gate, sp.store, sys, json;"
            f"print(json.dumps([n for n in {FORBIDDEN!r} if n in sys.modules]))",
        ],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert finished.returncode == 0, finished.stderr
    assert finished.stdout.strip() == "[]", (
        f"importing sp.gate/sp.store loaded {finished.stdout.strip()}; the "
        "Gate is authority only — engines and domain packages belong to the "
        "Host (ADR 0009)"
    )


@pytest.mark.acceptance
def test_the_gate_packages_reach_for_no_engine() -> None:
    """No space-reaching name survives in `sp/store/**` or `sp/gate.py`."""
    sources = sorted((REPO_ROOT / "src" / "sp" / "store").rglob("*.py")) + [
        REPO_ROOT / "src" / "sp" / "gate.py"
    ]
    assert len(sources) > 1, "the gate package sources went missing"
    offenders = {
        str(path.relative_to(REPO_ROOT)): [
            name for name in ENGINE_REACHES if name in path.read_text(encoding="utf-8")
        ]
        for path in sources
    }
    offenders = {path: names for path, names in offenders.items() if names}
    assert offenders == {}, (
        f"the Gate reaches for an engine: {offenders}; exploring and running "
        "a space are Host Commands, done in the Host process"
    )


@pytest.mark.acceptance
def test_a_fresh_core_gate_refuses_explore_and_chat() -> None:
    """The core Gate answers 404 for both moved doors, on a real app.

    404, not 501: these are not unconfigured Gate features, they are not
    Gate features. The Studio still calls `/gate/explore` and `/gate/chat` —
    the dev host composition mounts them (studio/dev/seed.py).
    """
    script = """
import json, tempfile
from pathlib import Path
from fastapi.testclient import TestClient
from sp.gate import create_app, init_gate

with tempfile.TemporaryDirectory() as directory:
    data_dir = Path(directory) / "gate"
    init_gate(data_dir, operator="maya")
    with TestClient(create_app(data_dir)) as client:
        print(json.dumps({
            "explore": client.get("/explore").status_code,
            "chat": client.get("/chat").status_code,
            "health": client.get("/health").status_code,
        }))
"""
    finished = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
    )
    assert finished.returncode == 0, finished.stderr
    served = finished.stdout.strip().splitlines()[-1]
    assert served == '{"explore": 404, "chat": 404, "health": 200}', served
