"""W2 — the refusal envelope must survive to the HTTP boundary.

Regression trap: these assertions fail if any route goes
back to `HTTPException(detail=str(error))` string details.
"""

from __future__ import annotations

import httpx
import pytest

from sp.api import AuthorizationRefused
from sp.local import mutating_headers

from tests.test_slice4 import (
    World,
    memory_golden_handbook_world,
    memory_world,
    phoenix_world,
)

__all__ = ["memory_golden_handbook_world", "memory_world", "phoenix_world"]


def test_w2_hard_refusal_speaks_the_envelope_on_the_wire(
    memory_world: World,
) -> None:
    agent = memory_world.agent
    response = httpx.post(
        f"{memory_world.process.url}/actors",
        headers=mutating_headers(agent),
        json={
            "name": "smuggled",
            "kind": "agent",
            "role": "agent",
            "reason": "wire envelope witness",
        },
        timeout=10.0,
    )

    assert response.status_code == 403
    body = response.json()
    assert set(body) == {"decision", "context"}, body
    assert body["decision"] is False
    assert isinstance(body["context"], dict)
    reason = body["context"]["reason"]
    assert isinstance(reason, str) and reason

    with pytest.raises(AuthorizationRefused) as caught:
        agent.actors.add(
            name="smuggled",
            kind="agent",
            role="agent",
            reason="wire envelope witness",
        )
    assert caught.value.context == body["context"]
