"""L-16 witnesses — the hydrated read: one round-trip, never an N+1.

`Session.query(include_records=True)` carries each row's full record back
with the page; `Releases.list()` rides that seam, so a host listing N sealed
releases pays exactly one `/query` and zero per-row `/resolve`.
"""

from __future__ import annotations

from typing import Any

import pytest

import sp
from sp.api import Session
from sp.records import KindManifest, Manifest, RecordFilter


def _seal_three(operator: sp.Session) -> dict[str, Manifest]:
    """Three sealed releases over exact Instance Version pins."""
    operator.register_kind(KindManifest(kind="definition", family="document-payload"))
    releases: dict[str, Manifest] = {}
    for index in range(3):
        version = operator.instances.create(
            kind="definition",
            name=f"definition-{index}",
            content={"index": index, "body": f"Definition {index}"},
            reason="record the evaluated Definition",
            scope=sp.ROOT,
        )
        releases[f"research-agent-{index}"] = operator.releases.seal(
            f"research-agent-{index}",
            {f"chapter-{index}": version},
            {"phoenix": {"experiment": f"research-agent-{index}", "passed": True}},
            "seal the evaluated Definition",
            sp.ROOT,
        )
    return releases


def _spy(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str]]:
    """Record every (method, path) the SDK puts on the wire."""
    calls: list[tuple[str, str]] = []
    original = Session._request

    def recording(self: Session, method: str, path: str, **kwargs: Any) -> Any:
        calls.append((method, path))
        return original(self, method, path, **kwargs)

    monkeypatch.setattr(Session, "_request", recording)
    return calls


def test_releases_list_is_one_hydrated_round_trip(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with sp.local.sandbox(operator="maya") as world:
        operator = world.login()
        sealed = _seal_three(operator)

        calls = _spy(monkeypatch)
        listed = operator.releases.list()

        # ONE round-trip for the whole list — and not one per-row resolve.
        assert calls == [("POST", "/query")]
        assert [call for call in calls if call[1] == "/resolve"] == []

        # All three arrive hydrated: role, subject, and their materials.
        assert {item.id for item in listed} == {item.id for item in sealed.values()}
        assert {item.role for item in listed} == {"release"}
        assert {item.subject for item in listed} == set(sealed)
        for item in listed:
            expected = sealed[item.subject]
            assert item.state["materials"] == expected.state["materials"]
            assert [
                (material.name, material.location) for material in item.materials
            ] == [
                (material.name, material.location) for material in expected.materials
            ]


def test_releases_list_refuses_an_unhydrated_page(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Falsifier: drop the hydration flag and the seam refuses, loudly."""
    with sp.local.sandbox(operator="maya") as world:
        operator = world.login()
        _seal_three(operator)

        unhydrated = Session.query

        def without_records(
            self: Session, record_filter: RecordFilter, **kwargs: Any
        ) -> Any:
            return unhydrated(
                self, record_filter, **{**kwargs, "include_records": False}
            )

        monkeypatch.setattr(Session, "query", without_records)
        with pytest.raises(sp.SpError, match="query hydration returned no payload"):
            operator.releases.list()


def test_releases_list_narrows_to_the_scope_subtree() -> None:
    with sp.local.sandbox(operator="maya") as world:
        operator = world.login()
        beacon = operator.scopes.create(
            parent=sp.ROOT, path="beacon", reason="L-16 scope witness"
        )
        operator.register_kind(
            KindManifest(kind="definition", family="document-payload")
        )
        version = operator.instances.create(
            kind="definition",
            name="scoped-definition",
            content={"body": "scoped"},
            reason="record the evaluated Definition",
            scope=beacon,
        )
        scoped = operator.releases.seal(
            "scoped-release",
            {"chapter-0": version},
            {"phoenix": {"experiment": "scoped", "passed": True}},
            "seal the evaluated Definition",
            beacon,
        )

        assert [item.id for item in operator.releases.list(scope=beacon)] == [
            scoped.id
        ]
        # The root anchor is the whole subtree, so the scoped release is in it.
        assert scoped.id in {item.id for item in operator.releases.list()}


def test_query_rows_carry_payloads_only_when_hydration_is_asked() -> None:
    with sp.local.sandbox(operator="maya") as world:
        operator = world.login()
        sealed = _seal_three(operator)
        release_filter = RecordFilter(record="manifest", role="release")

        projected = operator.query(release_filter)
        assert projected.count == len(sealed)
        assert [row.payload for row in projected.records] == [None] * len(sealed)

        hydrated = operator.query(release_filter, include_records=True)
        assert hydrated.count == len(sealed)
        for row in hydrated.records:
            assert isinstance(row.payload, dict)
            assert row.payload["id"] == row.id
            assert row.payload["role"] == "release"
