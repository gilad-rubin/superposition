from __future__ import annotations

import socket
import subprocess
import sys
import time
from pathlib import Path

import httpx
import pytest

import sp
from sp import (
    AuthorizationRefused,
    Conflict,
    Grant,
    KindManifest,
    NotFound,
    StaleSubject,
    init_gate,
)
from sp.local import InProcessGateServer


INSTRUCTION = "sp://instruction/financial-review"
SCHEMA = "sp://schema/financial-extraction"


def _register_definition_kinds(
    session: sp.Session, *, instruction_status: str = "active"
) -> None:
    session.register_kind(
        KindManifest(
            kind="instruction",
            family="document-payload",
            lifecycle=[instruction_status],
        )
    )
    session.register_kind(
        KindManifest(
            kind="schema",
            family="document-payload",
            lifecycle=["active"],
        )
    )


def test_residence_transfer_is_atomic_idempotent_and_parent_bound(
    tmp_path: Path, gate_server: InProcessGateServer
) -> None:
    source_dir = tmp_path / "source-residence"
    destination_dir = tmp_path / "destination-residence"
    source_bootstrap = init_gate(source_dir, operator="source-operator")
    destination_bootstrap = init_gate(
        destination_dir, operator="destination-operator"
    )
    source_mount = gate_server.mount(source_dir)
    destination_mount = gate_server.mount(destination_dir)
    source_world = sp.connect(source_mount.url)
    destination_world = sp.connect(destination_mount.url)
    try:
        source = source_world.login(source_bootstrap.credential)
        destination = destination_world.login(destination_bootstrap.credential)
        _register_definition_kinds(source)
        _register_definition_kinds(destination, instruction_status="approved")

        instruction_v1 = source.instances.create(
            kind="instruction",
            name="financial-review",
            content={"currency": "USD", "review_threshold": 1000},
            reason="birth the financial review instruction",
            scope=sp.ROOT,
        )
        instruction_v2 = source.instances.select(INSTRUCTION).publish(
            content={"currency": "USD", "review_threshold": 2500},
            reason="raise the review threshold in preprod",
        )
        schema_v1 = source.instances.create(
            kind="schema",
            name="financial-extraction",
            content={"fields": ["revenue", "expenses"]},
            reason="birth the financial extraction Schema",
            scope=sp.ROOT,
        )
        source.instances.create(
            kind="instruction",
            name="untransferred",
            content={"rule": "remain only in preprod"},
            reason="prove transfer is explicit",
            scope=sp.ROOT,
        )

        transfer = source.instances.export(
            [source.instances.select(INSTRUCTION), schema_v1]
        )
        assert [item.source_pin for item in transfer.items] == [
            instruction_v2.id,
            schema_v1.id,
        ]
        assert transfer.digest == transfer.computed_digest()

        destination_agent_registration = destination.actors.add(
            name="destination-agent",
            kind="agent",
            role="agent",
            reason="prove transfer import requires perform authority",
        )
        destination_agent = destination_world.login(
            destination_agent_registration.credential
        )
        with pytest.raises(
            AuthorizationRefused,
            match="instances.create.*missing perform grant",
        ):
            destination_agent.instances.import_transfer(
                transfer,
                expected_parents={INSTRUCTION: None, SCHEMA: None},
                reason="refuse an agent-owned production promotion",
                scope=sp.ROOT,
            )
        with pytest.raises(NotFound, match="instance is not registered"):
            destination.instances.select(INSTRUCTION)

        receipt = destination.instances.import_transfer(
            transfer,
            expected_parents={INSTRUCTION: None, SCHEMA: None},
            reason="promote the approved financial Definitions",
            scope=sp.ROOT,
        )
        assert [item.outcome for item in receipt.items] == ["born", "born"]
        assert receipt.destination_residence != transfer.source_residence
        destination_instruction = destination.instances.select(INSTRUCTION)
        destination_schema = destination.instances.select(SCHEMA)
        assert destination_instruction.content() == transfer.items[0].content
        assert destination_schema.content() == transfer.items[1].content
        assert destination_instruction.version.content_ref == instruction_v2.content_ref
        assert destination_schema.version.content_ref == schema_v1.content_ref
        assert destination_instruction.pin != instruction_v2.id
        assert destination_schema.pin != schema_v1.id
        assert destination_instruction.version.principal == destination_bootstrap.actor.id
        assert destination_instruction.version.scope_id == sp.ROOT
        assert destination_instruction.version.state["status"] == "approved"
        assert {
            edge.relation: edge.target
            for edge in destination_instruction.version.provenance
        } == {
            "promoted-from": instruction_v2.id,
            "source-residence": transfer.source_residence,
        }
        with pytest.raises(NotFound, match="instance is not registered"):
            destination.instances.select("instruction/untransferred")

        replay = destination.instances.import_transfer(
            transfer,
            expected_parents={INSTRUCTION: None, SCHEMA: None},
            reason="retry the same promotion after an ambiguous response",
            scope=sp.ROOT,
        )
        assert [item.outcome for item in replay.items] == ["existing", "existing"]
        assert [item.destination_pin for item in replay.items] == [
            destination_instruction.pin,
            destination_schema.pin,
        ]

        instruction_v3 = source.instances.select(INSTRUCTION).publish(
            content={"currency": "USD", "review_threshold": 5000},
            reason="approve enhanced review in preprod",
        )
        next_transfer = source.instances.export([instruction_v3])
        with pytest.raises(StaleSubject, match="expected None"):
            destination.instances.import_transfer(
                next_transfer,
                expected_parents={INSTRUCTION: None},
                reason="refuse a birth over an instruction that exists",
                scope=sp.ROOT,
            )
        assert destination.instances.select(INSTRUCTION).pin == destination_instruction.pin
        published = destination.instances.import_transfer(
            next_transfer,
            expected_parents={INSTRUCTION: destination_instruction},
            reason="promote the next approved instruction",
            scope=sp.ROOT,
        )
        assert published.items[0].outcome == "published"
        local_v2 = destination.instances.select(INSTRUCTION)
        assert local_v2.version.version == 2
        assert local_v2.content() == next_transfer.items[0].content
        assert {
            (edge.relation, edge.target) for edge in local_v2.version.provenance
        } >= {
            ("parent", destination_instruction.pin),
            ("birth-version", destination_instruction.pin),
            ("promoted-from", instruction_v3.id),
            ("source-residence", transfer.source_residence),
        }

        instruction_v4 = source.instances.select(INSTRUCTION).publish(
            content={"currency": "USD", "review_threshold": 7500},
            reason="prepare another preprod instruction",
        )
        divergent_transfer = source.instances.export([instruction_v4])
        local_override = local_v2.publish(
            content={"currency": "USD", "review_threshold": 6000},
            reason="move the destination independently",
        )
        with pytest.raises(StaleSubject, match="divergent destination parent"):
            destination.instances.import_transfer(
                divergent_transfer,
                expected_parents={INSTRUCTION: local_v2},
                reason="refuse a promotion against an old destination parent",
                scope=sp.ROOT,
            )
        assert destination.instances.select(INSTRUCTION).pin == local_override.id

        replay_after_divergence = destination.instances.import_transfer(
            transfer,
            expected_parents={INSTRUCTION: None, SCHEMA: None},
            reason="retry the original promotion after local divergence",
            scope=sp.ROOT,
        )
        assert [item.outcome for item in replay_after_divergence.items] == [
            "existing",
            "existing",
        ]
        assert replay_after_divergence.items[0].destination_pin == (
            destination_instruction.pin
        )
        assert destination.instances.select(INSTRUCTION).pin == local_override.id

        with pytest.raises(Conflict, match="must be independent"):
            source.instances.import_transfer(
                transfer,
                expected_parents={
                    INSTRUCTION: source.instances.select(INSTRUCTION),
                    SCHEMA: source.instances.select(SCHEMA),
                },
                reason="refuse importing a Residence into itself",
                scope=sp.ROOT,
            )

        source_instruction_v5 = source.instances.select(INSTRUCTION).publish(
            content={"currency": "USD", "review_threshold": 9000},
            reason="prepare an atomicity witness",
        )
        source_schema_v2 = source.instances.select(SCHEMA).publish(
            content={"fields": ["revenue", "expenses", "cash_flow"]},
            reason="prepare the paired Schema witness",
        )
        atomic_transfer = source.instances.export(
            [source_instruction_v5, source_schema_v2]
        )
        expected = {
            INSTRUCTION: destination.instances.select(INSTRUCTION),
            SCHEMA: destination.instances.select(SCHEMA),
        }
        before = {address: handle.pin for address, handle in expected.items()}
        blobs_before = {path.name for path in (destination_dir / "blobs").iterdir()}

        bad_digest = atomic_transfer.model_copy(update={"digest": "sha256:" + "0" * 64})
        with pytest.raises(Conflict, match="transfer digest does not match"):
            destination.instances.import_transfer(
                bad_digest,
                expected_parents=expected,
                reason="refuse a damaged transfer envelope",
                scope=sp.ROOT,
            )

        bad_item = atomic_transfer.items[1].model_copy(
            update={"source_pin": "sp://manifest/" + "0" * 64}
        )
        invalid_item = atomic_transfer.model_copy(
            update={"items": [atomic_transfer.items[0], bad_item]}
        )
        invalid_item = invalid_item.model_copy(
            update={"digest": invalid_item.computed_digest()}
        )
        with pytest.raises(Conflict, match="does not match its Manifest"):
            destination.instances.import_transfer(
                invalid_item,
                expected_parents=expected,
                reason="refuse one invalid item before writing either",
                scope=sp.ROOT,
            )

        assert {
            address: destination.instances.select(address).pin for address in before
        } == before
        assert {path.name for path in (destination_dir / "blobs").iterdir()} == (
            blobs_before
        )

        new_rule = source.instances.create(
            kind="instruction",
            name="new-financial-rule",
            content={"rule": "review negative margins"},
            reason="prepare a mixed-authority birth",
            scope=sp.ROOT,
        )
        mixed_transfer = source.instances.export([new_rule, source_schema_v2])
        create_only_registration = destination.actors.add(
            name="create-only-importer",
            kind="human",
            grants=[
                Grant(act="instances.create", scope_id=sp.ROOT, effect="perform")
            ],
            reason="prove mixed transfer authority is atomic",
        )
        create_only = destination_world.login(create_only_registration.credential)
        schema_before = destination.instances.select(SCHEMA)
        with pytest.raises(
            AuthorizationRefused,
            match="instances.publish.*missing perform grant",
        ):
            create_only.instances.import_transfer(
                mixed_transfer,
                expected_parents={
                    "sp://instruction/new-financial-rule": None,
                    SCHEMA: schema_before,
                },
                reason="refuse the whole mixed-authority batch",
                scope=sp.ROOT,
            )
        with pytest.raises(NotFound, match="instance is not registered"):
            destination.instances.select("instruction/new-financial-rule")
        assert destination.instances.select(SCHEMA).pin == schema_before.pin
        assert instruction_v1.id != instruction_v2.id
    finally:
        source_world.close()
        destination_world.close()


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


@pytest.mark.acceptance
def test_two_physical_gates_transfer_without_shared_storage(tmp_path: Path) -> None:
    source_dir = tmp_path / "physical-source"
    destination_dir = tmp_path / "physical-destination"
    source_bootstrap = init_gate(source_dir, operator="source-operator")
    destination_bootstrap = init_gate(
        destination_dir, operator="destination-operator"
    )
    source_process, source_url = _start_gate(source_dir)
    destination_process, destination_url = _start_gate(destination_dir)
    source_world = sp.connect(source_url)
    destination_world = sp.connect(destination_url)
    try:
        source = source_world.login(source_bootstrap.credential)
        destination = destination_world.login(destination_bootstrap.credential)
        source.register_kind(
            KindManifest(kind="instruction", family="document-payload")
        )
        destination.register_kind(
            KindManifest(kind="instruction", family="document-payload")
        )
        source_pin = source.instances.create(
            kind="instruction",
            name="financial-review",
            content={"currency": "USD", "review_threshold": 2500},
            reason="approve the physical transfer witness",
            scope=sp.ROOT,
        )

        transfer = source.instances.export([source_pin])
        receipt = destination.instances.import_transfer(
            transfer,
            expected_parents={INSTRUCTION: None},
            reason="land the caller-mediated transfer",
            scope=sp.ROOT,
        )

        destination_handle = destination.instances.select(INSTRUCTION)
        assert destination_handle.content() == {
            "currency": "USD",
            "review_threshold": 2500,
        }
        assert destination_handle.pin == receipt.items[0].destination_pin
        assert destination_handle.pin != source_pin.id
        assert transfer.source_residence != receipt.destination_residence
        digest = destination_handle.version.content_ref.removeprefix("sha256:")
        source_blob = source_dir / "blobs" / f"{digest}.json"
        destination_blob = destination_dir / "blobs" / f"{digest}.json"
        assert source_blob.read_bytes() == destination_blob.read_bytes()
        assert source_blob.stat().st_ino != destination_blob.stat().st_ino
    finally:
        source_world.close()
        destination_world.close()
        for process in (source_process, destination_process):
            process.terminate()
            process.wait(timeout=10)
