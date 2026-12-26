"""The shared routing config space used by notebooks/02-scopes-and-variants.ipynb.

Lives in a real file (not inline in a notebook cell) because `sp`'s exact-identity
machinery calls `inspect.getsource()` on any dataclass a space returns, which hard-fails
for anything defined at notebook `__main__` scope.

The same space as `tests/test_two_workspace_journey.py`, PRD 0013's acceptance test.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import ClassVar

from hypster import HP


@dataclass(frozen=True)
class RoutingPolicy:
    """The inert runtime a routing resolution constructs (journey-owned)."""

    instruction: str
    top_k: int
    escalation_threshold: int
    shift: str

    input_signature: ClassVar[dict[str, str]] = {"question": "str"}


def routing_space(hp: HP) -> RoutingPolicy:
    """The shared routing configuration space both workspaces resolve."""
    return RoutingPolicy(
        instruction=hp.text("follow the base runbook", name="instruction"),
        top_k=hp.int(5, name="top_k", min=1, max=5),
        escalation_threshold=hp.int(0, name="escalation_threshold", min=0, max=10),
        shift=hp.select(
            ["day", "night"], name="shift", default="day", options_only=True
        ),
    )
