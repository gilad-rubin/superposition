"""T13 contract witnesses: doors are honest discovery metadata only."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path

import pytest
from hypergraph import SyncRunner

import sp
from projects.handbook_demo import (
    demo_qa_space,
    page_index_space,
    runbook_ingest_space,
    synthetic_2026_pdf,
)
from projects.handbook_demo.records import DocumentPage
from sp import Conflict, init_gate
from sp.local import InProcessGateServer
from sp.records import KindManifest


def _operator(
    tmp_path: Path, gate_server: InProcessGateServer, *, name: str
) -> tuple[sp.Session, sp.World]:
    data_dir = tmp_path / name
    bootstrap = init_gate(data_dir, operator="maya")
    server = gate_server.mount(data_dir)
    world = sp.connect(server.url)
    return world.login(bootstrap.credential), world


def test_kind_registration_refuses_a_door_to_an_unregistered_runnable(
    tmp_path: Path, gate_server: InProcessGateServer
) -> None:
    gate, world = _operator(tmp_path, gate_server, name="missing-door")
    declaration = KindManifest(
        kind="journal",
        family="config-backed",
        doors={"query": "journal-query"},
    )
    try:
        with pytest.raises(
            Conflict,
            match=r"kind 'journal'.*door 'query'.*runnable 'journal-query'.*not registered",
        ):
            gate.register_kind(declaration)

        gate.runnables.register("journal-query", space=demo_qa_space, scope=sp.ROOT)
        registered = gate.register_kind(declaration)

        assert registered.subject == "journal"
        assert gate.kind("journal") == declaration
    finally:
        world.close()


def test_state_backed_kind_declares_its_creation_operation(
    tmp_path: Path, gate_server: InProcessGateServer
) -> None:
    gate, world = _operator(tmp_path, gate_server, name="creation-operation")
    try:
        with pytest.raises(
            Conflict,
            match=r"kind 'journal'.*creation operation 'journal-create'.*not registered",
        ):
            gate.register_kind(
                KindManifest(
                    kind="journal",
                    family="state-backed",
                    creation_operation="journal-create",
                )
            )

        gate.runnables.register("journal-create", space=demo_qa_space, scope=sp.ROOT)
        gate.register_kind(
            KindManifest(
                kind="journal",
                family="state-backed",
                creation_operation="journal-create",
            )
        )

        assert gate.kind("journal").creation_operation == "journal-create"
    finally:
        world.close()


def test_manifest_wire_discovers_the_ordinary_loop_and_handle_projects_it_read_only(
    tmp_path: Path, gate_server: InProcessGateServer
) -> None:
    gate, world = _operator(tmp_path, gate_server, name="discovery")
    try:
        doors = {
            "ingest": "runbook-ingest",
            "index": "page-index",
        }
        gate.runnables.register(
            "runbook-ingest", space=runbook_ingest_space, scope=sp.ROOT
        )
        gate.runnables.register("page-index", space=page_index_space, scope=sp.ROOT)
        gate.register_kind(
            KindManifest(
                kind="handbook-knowledge-base",
                family="state-backed",
                doors=doors,
                meta={"station": "str"},
            )
        )
        gate.instances.create(
            scope=sp.ROOT,
            kind="handbook-knowledge-base",
            name="handbook-notes",
            using="runbook-ingest",
            reason="register the handbook knowledge base",
        )

        manifest_wire = gate.kind("handbook-knowledge-base").model_dump(mode="json")
        assert manifest_wire["doors"] == doors

        handle = gate.instances.select("handbook-knowledge-base/handbook-notes")
        assert isinstance(handle.doors, Mapping)
        assert set(handle.doors) == set(doors)
        for door, runnable in doors.items():
            pointer = handle.doors[door]
            assert pointer.runnable == runnable
            assert pointer.address == f"sp://runnable/{runnable}"
            assert isinstance(pointer.runnable, str)
            assert not callable(pointer)
        with pytest.raises(TypeError):
            handle.doors["ingest"] = handle.doors["ingest"]  # type: ignore[index]

        ingest_name = manifest_wire["doors"]["ingest"]
        configured_ingest = gate.runnables[ingest_name].configure()
        ingest_output = SyncRunner().run(
            configured_ingest.runtime,
            {"pdf_bytes": synthetic_2026_pdf()},
        ).values
        assert len(ingest_output["index_rows"]) == 1

        index_name = manifest_wire["doors"]["index"]
        configured_index = gate.runnables[index_name].configure()
        index_output = SyncRunner().run(
            configured_index.runtime,
            {
                "pages": [
                    DocumentPage(
                        page_number=1,
                        text="Check the refund amount before approval.",
                    )
                ]
            },
        ).values
        assert len(index_output["index_rows"]) == 1
        assert (
            index_output["index_rows"][0].text
            == "Check the refund amount before approval."
        )

        assert not hasattr(handle, "upload")
        assert not hasattr(handle, "add_index")
        assert not hasattr(handle, "search")
    finally:
        world.close()
