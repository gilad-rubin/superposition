"""Run the keyless deterministic Slice 4 verdict-to-evaluation walkthrough."""

from __future__ import annotations

import argparse
import os
import socket
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path

import httpx
from phoenix.client import Client

from projects.handbook_demo import (
    HandbookSession as Gate,
    handbook_agent_space,
    handbook_judge_space,
    load_serving_profile,
    page_index_space,
    runbook_ingest_space,
    split_serving_profile,
    text_pdf_bytes,
)
from scripts.handbook_demo_model import BoundaryModelProvider
from scripts.handbook_demo_loop import add_index, upload as run_upload
import sp
from sp import ApprovalRequired, ComparisonRefusal, Manifest, PhoenixBridge, init_gate


QUESTION = "What service credit does the SLA runbook specify?"
EXPECTED_ANSWER = "The runbook specifies Service credit 5 USD/seat by EOD."
SLA_RUNBOOK = Path("Ops/Support Ops - SLA credits and escalation.pdf")
PHOENIX_SECRET = "slice4-demo-server-secret-slice4-demo-1234a"
PHOENIX_ADMIN_SECRET = "slice4-demo-admin-secret-slice4-demo-1234a"


def _free_port() -> int:
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        return int(listener.getsockname()[1])


def _wait_for_http(
    process: subprocess.Popen[str], url: str, log_path: Path, timeout: float
) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise RuntimeError(log_path.read_text(encoding="utf-8"))
        try:
            if httpx.get(url, timeout=0.2).status_code == 200:
                return
        except httpx.HTTPError:
            time.sleep(0.05)
    process.terminate()
    process.wait(timeout=10)
    raise RuntimeError(f"process did not become ready: {url}")


@dataclass(frozen=True)
class PhoenixIdentity:
    user_id: str
    api_key: str


def _create_phoenix_user(
    url: str, *, username: str, email: str, password: str
) -> PhoenixIdentity:
    response = httpx.post(
        f"{url}/v1/users",
        headers={"Authorization": f"Bearer {PHOENIX_ADMIN_SECRET}"},
        json={
            "user": {
                "auth_method": "LOCAL",
                "email": email,
                "username": username,
                "role": "MEMBER",
                "password": password,
            },
            "send_welcome_email": False,
        },
        timeout=10,
    )
    response.raise_for_status()
    user_id = str(response.json()["data"]["id"])
    with httpx.Client(timeout=10) as session:
        session.post(
            f"{url}/auth/login", json={"email": email, "password": password}
        ).raise_for_status()
        key_response = session.post(
            f"{url}/graphql",
            json={
                "query": (
                    'mutation { createUserApiKey(input: {name: "slice4-demo"}) '
                    "{ jwt apiKey { id } } }"
                )
            },
        )
        key_response.raise_for_status()
        body = key_response.json()
    if "errors" in body:
        raise RuntimeError(str(body["errors"]))
    api_key = str(body["data"]["createUserApiKey"]["jwt"])
    principal = httpx.get(
        f"{url}/v1/user",
        headers={"Authorization": f"Bearer {api_key}"},
        timeout=10,
    )
    principal.raise_for_status()
    if principal.json()["data"]["id"] != user_id:
        raise RuntimeError("Phoenix API key resolved to a different user")
    return PhoenixIdentity(user_id=user_id, api_key=api_key)


def _start_phoenix(data_dir: Path, port: int, log_path: Path) -> subprocess.Popen[str]:
    environment = os.environ.copy()
    environment.update(
        {
            "PHOENIX_HOST": "127.0.0.1",
            "PHOENIX_PORT": str(port),
            "PHOENIX_GRPC_PORT": str(_free_port()),
            "PHOENIX_WORKING_DIR": str(data_dir),
            "PHOENIX_ENABLE_AUTH": "True",
            "PHOENIX_SECRET": PHOENIX_SECRET,
            "PHOENIX_ADMIN_SECRET": PHOENIX_ADMIN_SECRET,
            "PHOENIX_DEFAULT_ADMIN_INITIAL_PASSWORD": "Admin-pass-1234!",
            "PHOENIX_DISABLE_RATE_LIMIT": "True",
        }
    )
    with log_path.open("w", encoding="utf-8") as output:
        process = subprocess.Popen(
            [str(Path(sys.executable).with_name("phoenix")), "serve"],
            env=environment,
            stdout=output,
            stderr=subprocess.STDOUT,
            text=True,
        )
    _wait_for_http(process, f"http://127.0.0.1:{port}/readyz", log_path, timeout=90)
    return process


def _start_gate(
    data_dir: Path,
    port: int,
    log_path: Path,
    *,
    phoenix_url: str,
    phoenix_key: str,
) -> subprocess.Popen[str]:
    environment = os.environ.copy()
    environment.update(
        {
            "SP_PHOENIX_URL": phoenix_url,
            "SP_PHOENIX_PROJECT": "superposition-slice4-demo",
            "SP_PHOENIX_API_KEY": phoenix_key,
        }
    )
    with log_path.open("w", encoding="utf-8") as output:
        process = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "projects.handbook_demo.gate",
                "serve",
                "--data-dir",
                str(data_dir),
                "--port",
                str(port),
            ],
            env=environment,
            stdout=output,
            stderr=subprocess.STDOUT,
            text=True,
        )
    _wait_for_http(process, f"http://127.0.0.1:{port}/health", log_path, timeout=20)
    return process


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", type=Path, default=Path(".sp/slice4-demo"))
    parser.add_argument(
        "--corpus-dir",
        type=Path,
        default=Path(__file__).resolve().parents[1]
        / "projects/handbook_demo/corpus",
    )
    args = parser.parse_args()
    root = args.data_dir.resolve()
    if root.exists():
        raise SystemExit(f"demo data directory must be fresh: {root}")
    root.mkdir(parents=True)
    phoenix_dir = root / "phoenix"
    gate_dir = root / "gate"
    phoenix_dir.mkdir()

    phoenix_process: subprocess.Popen[str] | None = None
    gate_process: subprocess.Popen[str] | None = None
    try:
        print(
            "1. Start authenticated local Phoenix and a fresh gate (no API key needed)."
        )
        phoenix_port = _free_port()
        gate_port = _free_port()
        phoenix_process = _start_phoenix(
            phoenix_dir, phoenix_port, phoenix_dir / "server.log"
        )
        phoenix_url = f"http://127.0.0.1:{phoenix_port}"
        dan_identity = _create_phoenix_user(
            phoenix_url,
            username="dan",
            email="dan@example.com",
            password="Dan-pass-1234!",
        )
        machine_identity = _create_phoenix_user(
            phoenix_url,
            username="unmapped-machine",
            email="machine@example.com",
            password="Machine-pass-1234!",
        )
        bootstrap = init_gate(gate_dir, operator="maya")
        gate_process = _start_gate(
            gate_dir,
            gate_port,
            root / "gate.log",
            phoenix_url=phoenix_url,
            phoenix_key=dan_identity.api_key,
        )
        gate_url = f"http://127.0.0.1:{gate_port}"
        world = sp.connect(gate_url)
        operator = Gate(world, bootstrap.credential)
        dan_actor = operator.actors.add(
            name="dan", kind="human", role="expert", reason="slice4 demo cast"
        )
        noam_actor = operator.actors.add(
            name="noam", kind="agent", role="agent", reason="slice4 demo cast"
        )
        operator.set_actor_alias(
            dan_actor.actor.id,
            system="phoenix",
            alias=dan_identity.user_id,
            reason="bind dan to his Phoenix identity",
        )
        expert = Gate(world, dan_actor.credential)
        agent = Gate(world, noam_actor.credential)
        bridge = PhoenixBridge(
            phoenix_url,
            project_name="superposition-slice4-demo",
            api_key=dan_identity.api_key,
        )
        for name, space in (
            ("runbook-ingest", runbook_ingest_space),
            ("handbook-agent", handbook_agent_space),
            ("page-index", page_index_space),
        ):
            operator.runnables.register(name, space=space, scope=sp.ROOT)

        print(
            "2. Build the handbook KB, its serving profile, and one bad answer trace."
        )
        kb_birth = expert.instances.create(
            scope=sp.ROOT,
            kind="knowledge-base",
            name="handbook-kb",
            using="runbook-ingest",
            reason="birth the runbook knowledge base",
        )
        if not isinstance(kb_birth, Manifest):
            raise RuntimeError("human KB creation did not produce an instance version")
        runbook_path = args.corpus_dir / SLA_RUNBOOK
        run_upload(
            expert.instances.select("knowledge-base/handbook-kb"),
            using="runbook-ingest",
            filename=runbook_path.name,
            content=runbook_path.read_bytes(),
            meta={"station": "Ops"},
            reason="ingest the SLA runbook",
            bridge=bridge,
        )
        kb_name, profile_values = split_serving_profile(load_serving_profile())
        serving = expert.runnable("handbook-agent", space=handbook_agent_space)
        profile_birth = expert.instances.create(
            scope=sp.ROOT,
            kind="product-variant",
            name="demo-workspace",
            using="handbook-agent",
            values=profile_values,
            uses={"kb": expert.instances.select(f"knowledge-base/{kb_name}")},
            reason="birth the demo serving profile",
        )
        if not isinstance(profile_birth, Manifest):
            raise RuntimeError(
                "human profile creation did not produce an instance version"
            )
        bad_answer = serving.ask(
            question=QUESTION,
            end_user_id="slice4-demo-user",
            profile="demo-workspace",
            values={"use_citations": True},
            bridge=bridge,
            model_provider=BoundaryModelProvider(
                "The runbook gives no credit amount."
            ),
        )
        print(f"   bad answer: {bad_answer.answer}")

        print(
            "3. Dan files a mapped verdict; an unmapped Phoenix user reads as machine."
        )
        expert.file_verdict(
            trace_id=bad_answer.trace_id,
            correct=False,
            unsafe_omission=True,
            note="The answer omitted the runbook's explicit credit amount.",
        )
        root_span = next(
            span
            for span in bridge.trace(bad_answer.trace_id).spans
            if not span.parent_id
        )
        Client(
            base_url=phoenix_url, api_key=machine_identity.api_key
        ).spans.add_span_annotation(
            span_id=root_span.id,
            annotation_name="expert-verdict",
            annotator_kind="HUMAN",
            label="incorrect",
            score=0.0,
            explanation="Unmapped external reviewer.",
            metadata={"unsafe_omission": False},
            identifier="unmapped-external-reviewer",
            sync=True,
        )
        mapped_readback = expert.verdicts(bad_answer.trace_id)
        print(
            "   read-back: "
            + ", ".join(
                f"source={item.source} actor={item.actor}" for item in mapped_readback
            )
        )

        print("4. Noam parks one golden; Dan admits the exact frozen proposal.")
        empty_version = expert.instances.create(
            scope=sp.ROOT,
            kind="test-set",
            name="handbook-goldens",
            using="handbook-agent",
            values=profile_values,
            uses={"kb": expert.instances.select(f"knowledge-base/{kb_name}")},
            reason="birth the empty handbook regression set",
        )
        if not isinstance(empty_version, Manifest):
            raise RuntimeError("human test-set creation did not produce a version")
        try:
            agent.propose_golden(
                instance="handbook-goldens",
                source_trace_id=bad_answer.trace_id,
                expected_answer=EXPECTED_ANSWER,
                reason="retain the unsafe omission as a regression case",
            )
        except ApprovalRequired as parked:
            proposal = operator.decision(parked.decision.id)
        else:
            raise RuntimeError("Golden proposal did not return an AARP park envelope")
        print(
            f"   pending: {proposal.id}; v{empty_version.version} has "
            f"{len(expert.test_set(empty_version.id).goldens)} goldens"
        )
        admitted_version = expert.instances.select("test-set/handbook-goldens").decide(
            proposal.id,
            option="approve",
            reason="admit the deterministic regression case",
        )
        if not isinstance(admitted_version, Manifest):
            raise RuntimeError("golden admission did not produce an instance version")
        print(
            f"   admitted: v{admitted_version.version} has "
            f"{len(expert.test_set(admitted_version.id).goldens)} golden"
        )

        print("5. Prepare a second index without re-uploading the SLA runbook.")
        run_upload(
            expert.instances.select("knowledge-base/handbook-kb"),
            using="runbook-ingest",
            filename="unrelated vendor runbook.pdf",
            content=text_pdf_bytes(
                [
                    "Supplier runbook. Email the courier for an annual incident review after the contract review."
                ]
            ),
            meta={"station": "Ops"},
            reason="add the deterministic comparison distractor",
            bridge=bridge,
        )
        add_index(
            operator.instances.select("knowledge-base/handbook-kb"),
            using="page-index",
            name="alternate",
            values={"embedder": "local-b"},
            reason="prepare the alternate deterministic index",
            bridge=bridge,
        )
        judge = operator.runnables.register(
            "handbook-judge", space=handbook_judge_space, scope=sp.ROOT
        )

        print("6. Compare default against alternate with only index changed.")
        common = {
            "test_set_version": admitted_version.id,
            "judge": judge,
            "judge_values": None,
            "profile": "demo-workspace",
            "bridge": bridge,
        }
        baseline = serving.evaluate(
            target_values={
                "index": "default",
                "use_citations": False,
                "retrieval_limit": 1,
            },
            model_provider=BoundaryModelProvider(None),
            **common,
        )
        candidate = serving.evaluate(
            target_values={
                "index": "alternate",
                "use_citations": False,
                "retrieval_limit": 1,
            },
            model_provider=BoundaryModelProvider(None),
            **common,
        )
        comparison = operator.compare_evaluations(baseline, candidate)
        print(
            f"   pass rate: {baseline.aggregates[0].pass_rate:.1f} -> "
            f"{candidate.aggregates[0].pass_rate:.1f}"
        )
        print(f"   changed leaf: {comparison.changed_parameter.model_dump()}")
        print(f"   case movement: {comparison.cases[0].movement}")

        print("7. A two-leaf comparison refuses and names the full semantic diff.")
        confounded = serving.evaluate(
            target_values={
                "index": "alternate",
                "use_citations": True,
                "retrieval_limit": 1,
            },
            model_provider=BoundaryModelProvider(None),
            **common,
        )
        try:
            operator.compare_evaluations(baseline, confounded)
        except ComparisonRefusal as refusal:
            print(
                "   refused changes: "
                f"{[change.model_dump() for change in refusal.changes]}"
            )
        else:
            raise RuntimeError("confounded comparison was not refused")
    finally:
        if gate_process is not None and gate_process.poll() is None:
            gate_process.terminate()
            gate_process.wait(timeout=10)
        if phoenix_process is not None and phoenix_process.poll() is None:
            phoenix_process.terminate()
            phoenix_process.wait(timeout=15)


if __name__ == "__main__":
    main()
