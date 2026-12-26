from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from projects.handbook_demo import demo_qa_space
import sp
from sp import Manifest, NotFound, init_gate
from sp.local import InProcessGateServer, copy_world, worker_identity
from tests.test_slice4 import (
    GoldenWorldSeed,
    memory_golden_handbook_world,
)


__all__ = ["memory_golden_handbook_world"]


ROOT = Path(__file__).resolve().parents[1]


def test_copied_worlds_cannot_observe_each_others_writes(
    tmp_path: Path,
    gate_server: InProcessGateServer,
    memory_golden_handbook_world: GoldenWorldSeed,
) -> None:
    seed = memory_golden_handbook_world
    first = copy_world(seed.data_dir, tmp_path / "copies", worker="gw0", test="first")
    second = copy_world(seed.data_dir, tmp_path / "copies", worker="gw1", test="second")
    seed_blobs = {
        path.relative_to(seed.data_dir)
        for path in (seed.data_dir / "blobs").rglob("*")
        if path.is_file()
    }
    first_server = gate_server.mount(first)
    second_server = gate_server.mount(second)
    first_world = sp.connect(first_server.url)
    second_world = sp.connect(second_server.url)
    try:
        first_gate = first_world.login(seed.expert_credential)
        second_gate = second_world.login(seed.operator_credential)
        created = first_gate.instances.create(scope=sp.ROOT,
            kind="knowledge-base",
            name="first-copy-only",
            using="runbook-ingest",
            reason="prove copied database and blobs are isolated",
        )
        assert isinstance(created, Manifest)
        assert "first-copy-only" in {item.name for item in first_gate.instances.list()}
        assert "first-copy-only" not in {
            item.name for item in second_gate.instances.list()
        }
        first_blobs = {
            path.relative_to(first)
            for path in (first / "blobs").rglob("*")
            if path.is_file()
        }
        second_blobs = {
            path.relative_to(second)
            for path in (second / "blobs").rglob("*")
            if path.is_file()
        }
        retained_seed_blobs = {
            path.relative_to(seed.data_dir)
            for path in (seed.data_dir / "blobs").rglob("*")
            if path.is_file()
        }
        assert first_blobs > seed_blobs
        assert second_blobs == retained_seed_blobs == seed_blobs
    finally:
        first_world.close()
        second_world.close()
        first_server.terminate()
        second_server.terminate()


def test_worker_identity_separates_data_dirs_and_phoenix_projects() -> None:
    first = worker_identity(worker="gw0", test="same-test")
    second = worker_identity(worker="gw1", test="same-test")

    assert first.data_dir_token != second.data_dir_token
    assert first.phoenix_project != second.phoenix_project


def test_every_prd_0002_through_0008_claim_has_a_concrete_test_home() -> None:
    claim_map = json.loads((ROOT / "tests" / "claim-map.json").read_text())
    expected = {
        "0002": {f"C{index}" for index in range(1, 11)},
        **{
            prd: {f"K{index}" for index in range(1, 11)}
            for prd in ("0003", "0004", "0005", "0006", "0007", "0008")
        },
    }
    expected["0005"] -= {"K1", "K2", "K3", "K9", "K10"}
    expected["0008"] -= {"K5", "K10"}

    assert set(claim_map) == set(expected)
    for prd, claims in expected.items():
        assert set(claim_map[prd]) == claims
        for claim, home in claim_map[prd].items():
            path = ROOT / home["file"]
            assert path.is_file(), f"{prd} {claim} names missing file {path}"
            assert home["test"] in path.read_text(encoding="utf-8"), (
                f"{prd} {claim} names missing test {home['test']}"
            )


def test_prd0007_k3_public_resolver_is_uniform_and_unknown_ids_fail(
    tmp_path: Path, gate_server: InProcessGateServer
) -> None:
    data_dir = tmp_path / "uniform-resolver"
    bootstrap = init_gate(data_dir, operator="maya")
    server = gate_server.mount(data_dir)
    world = sp.connect(server.url)
    try:
        gate = world.login(bootstrap.credential)
        runnable = gate.runnables.register(
            "uniform", space=demo_qa_space, scope=sp.ROOT
        )
        resolution = runnable.configure(values={"top_k": 1}).resolution
        expert_receipt = gate.actors.add(
            name="dan", kind="human", role="expert", reason="test: role-bundle actor"
        )
        expert = world.login(expert_receipt.credential)
        version = expert.instances.create(scope=sp.ROOT,
            kind="knowledge-base",
            name="uniform-kb",
            using="uniform",
            reason="prove uniform manifest resolution",
        )
        assert isinstance(version, Manifest)
        assert {resolution.id.split("/")[2], version.id.split("/")[2]} == {"manifest"}
        assert gate.resolve(resolution.id) == resolution
        assert gate.resolve(version.id) == version
        with pytest.raises(NotFound, match="not found"):
            gate.resolve("sp://unknown/" + "0" * 64)
    finally:
        world.close()
        server.terminate()


def test_prd0007_k6_core_has_no_handbook_imports_or_domain_owners() -> None:
    forbidden_owners = re.compile(
        r"^(class|def) (Document|DocumentPage|SearchHit|Upload|NamedIndex|KnowledgeBaseStore)\b",
        re.MULTILINE,
    )
    assert forbidden_owners.search("class Document:\n") is not None
    for path in (ROOT / "src" / "sp").glob("*.py"):
        source = path.read_text(encoding="utf-8")
        assert "projects.handbook_demo" not in source, path
        assert forbidden_owners.search(source) is None, path


def test_prd0007_k10_public_mint_runs_outside_git(
    tmp_path: Path,
    gate_server: InProcessGateServer,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    outside = tmp_path / "parents-have-no-repository" / "caller"
    outside.mkdir(parents=True)
    assert all(not (path / ".git").exists() for path in [outside, *outside.parents])
    monkeypatch.chdir(outside)
    data_dir = outside / "world"
    bootstrap = init_gate(data_dir, operator="maya")
    server = gate_server.mount(data_dir)
    world = sp.connect(server.url)
    try:
        gate = world.login(bootstrap.credential)
        resolution = gate.runnables.register(
            "outside-git", space=demo_qa_space, scope=sp.ROOT
        ).configure(values={"top_k": 1}).resolution
        assert resolution.id.startswith("sp://manifest/")
    finally:
        world.close()
        server.terminate()
