"""Run the Superposition handbook release walkthrough.

The tier-2 real-provider run (OPENAI_API_KEY from the operator's untracked
.env) is the operator's LOCAL pre-ship ritual (ADR 0003) — it is never
automated and the key never becomes a repo secret. The keyless
--deterministic-model path is what CI and K9 exercise.
"""

from __future__ import annotations

import argparse
import os
import re
import socket
import subprocess
import sys
import time
from pathlib import Path


QUESTION = "What service credit amount does the SLA runbook specify?"
EXPECTED_ANSWER = "Service credit 5 USD/seat by end of day"
STABLE_LIVE_FACT = "Service credit 5 USD/seat by EOD"
DOCUMENT_TITLE = "Support Ops - SLA credits and escalation"
REGRESSION_DOCUMENT_TITLE = "Support Ops - SLA intake checklist"
REGRESSION_KB = "handbook-regression-kb"
DEPLOYMENT = "handbook-production"

_STABLE_LIVE_FACT_PATTERN = re.compile(
    r"\bservice credit\s+5\s*USD/seat\s+by\s+(?:eod\b|end\s+of\s+day(?:\s*\(eod\))?)",
    re.IGNORECASE,
)


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--data-dir",
        type=Path,
        default=Path(".sp/walkthrough-gate"),
        help="fresh directory for the local Gate",
    )
    parser.add_argument(
        "--deterministic-model",
        action="store_true",
        help="use the local deterministic model boundary instead of OpenAI",
    )
    return parser.parse_args()


def _free_port() -> int:
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        return int(listener.getsockname()[1])


def _wait_for_gate(
    process: subprocess.Popen[str], url: str, log_path: Path, *, timeout: float
) -> None:
    import httpx

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise RuntimeError(log_path.read_text(encoding="utf-8"))
        try:
            if httpx.get(f"{url}/health", timeout=0.2).status_code == 200:
                return
        except httpx.HTTPError:
            time.sleep(0.05)
    process.terminate()
    process.wait(timeout=10)
    raise RuntimeError(f"Gate did not become ready: {url}")


def _start_gate(data_dir: Path, log_path: Path) -> tuple[subprocess.Popen[str], str]:
    port = _free_port()
    url = f"http://127.0.0.1:{port}"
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
            env=os.environ.copy(),
            stdout=output,
            stderr=subprocess.STDOUT,
            text=True,
        )
    _wait_for_gate(process, url, log_path, timeout=20)
    return process, url


def _require_environment(*, deterministic_model: bool) -> None:
    if not deterministic_model and not os.environ.get("OPENAI_API_KEY"):
        raise SystemExit(
            "OPENAI_API_KEY is required for the default OpenAI walkthrough; "
            "pass --deterministic-model for the local keyless model boundary."
        )
    missing = [
        name
        for name in ("SP_PHOENIX_URL", "SP_PHOENIX_PROJECT", "SP_PHOENIX_API_KEY")
        if not os.environ.get(name)
    ]
    if missing:
        raise SystemExit(f"missing required Phoenix environment: {', '.join(missing)}")


def _contains_stable_fact(answer: str) -> bool:
    return _STABLE_LIVE_FACT_PATTERN.search(answer) is not None


def _require_stable_fact(answer: str) -> None:
    if not _contains_stable_fact(answer):
        raise RuntimeError(
            f"live answer did not contain the required fact: {STABLE_LIVE_FACT}"
        )


def _require_regression_source(answer: str) -> None:
    if _contains_stable_fact(answer):
        raise RuntimeError(
            "regression source contained the accepted stable fact instead of "
            "demonstrating its absence"
        )


def _require_single_passing_evaluation(*, passed: int, total: int) -> None:
    if (passed, total) != (1, 1):
        raise RuntimeError(
            f"release evaluation must be exactly 1/1 passed, got {passed}/{total}"
        )


def _run(args: argparse.Namespace) -> None:
    from projects.handbook_demo import (
        HandbookSession as Gate,
        handbook_agent_space,
        handbook_judge_space,
        kb_retrieval_space,
        load_serving_profile,
        runbook_ingest_space,
        split_serving_profile,
        text_pdf_bytes,
    )
    from scripts.handbook_demo_model import BoundaryModelProvider
    from scripts.handbook_demo_loop import upload as run_upload
    import sp
    from sp import ApprovalRequired, Manifest, PhoenixBridge, RecordFilter, init_gate

    data_dir = args.data_dir.resolve()
    if data_dir.exists():
        raise SystemExit(f"walkthrough data directory must be fresh: {data_dir}")

    def provider(answer: str | None = None):
        if not args.deterministic_model:
            return None
        return BoundaryModelProvider(answer)

    bootstrap = init_gate(data_dir, operator="maya")
    gate_process: subprocess.Popen[str] | None = None
    try:
        gate_process, gate_url = _start_gate(data_dir, data_dir / "gate.log")
        world = sp.connect(gate_url)
        operator = Gate(world, bootstrap.credential)
        dan_actor = operator.actors.add(
            name="dan", kind="human", role="expert", reason="walkthrough cast"
        )
        noam_actor = operator.actors.add(
            name="noam", kind="agent", role="agent", reason="walkthrough cast"
        )
        expert = Gate(world, dan_actor.credential)
        agent = Gate(world, noam_actor.credential)
        bridge = PhoenixBridge(
            os.environ["SP_PHOENIX_URL"],
            project_name=os.environ["SP_PHOENIX_PROJECT"],
            api_key=os.environ["SP_PHOENIX_API_KEY"],
        )
        for name, space in (
            ("runbook-ingest", runbook_ingest_space),
            ("handbook-agent", handbook_agent_space),
            ("kb-retrieval", kb_retrieval_space),
        ):
            # A runnable name is a phone-book entry; the one registry lives
            # at the root scope, so registration needs no scope=.
            operator.runnables.register(name, space=space)

        mode = (
            "local deterministic model boundary"
            if args.deterministic_model
            else "OpenAI model provider"
        )
        print("# Superposition")
        print(f"\nModel: {mode}")
        print("\n## Retain one handbook regression case")

        expert.instances.create(
            kind="knowledge-base",
            name="handbook-kb",
            using="runbook-ingest",
            scope=sp.ROOT,
            reason="birth the walkthrough knowledge base",
        )
        expert.instances.create(
            kind="knowledge-base",
            name=REGRESSION_KB,
            using="runbook-ingest",
            scope=sp.ROOT,
            reason="birth the isolated regression-source knowledge base",
        )
        regression_upload = run_upload(
            expert.instances.select(f"knowledge-base/{REGRESSION_KB}"),
            using="runbook-ingest",
            filename=f"{REGRESSION_DOCUMENT_TITLE}.pdf",
            content=text_pdf_bytes(
                [
                    f"{REGRESSION_DOCUMENT_TITLE}. File an incident review before "
                    "approval. This intake checklist does not state a standard "
                    "credit or amount."
                ]
            ),
            meta={"station": "Ops"},
            reason="ingest the amount-free intake checklist",
            bridge=bridge,
        )
        if regression_upload.status != "applied":
            raise RuntimeError("the amount-free regression source upload was not applied")

        kb_name, profile_values = split_serving_profile(load_serving_profile())
        serving = expert.runnable("handbook-agent", space=handbook_agent_space)
        expert.instances.create(
            kind="product-variant",
            name="demo-workspace",
            using="handbook-agent",
            values=profile_values,
            uses={"kb": expert.instances.select(f"knowledge-base/{kb_name}")},
            scope=sp.ROOT,
            reason="birth the walkthrough serving profile",
        )
        expert.instances.create(
            kind="product-variant",
            name="walkthrough-regression-source",
            using="handbook-agent",
            values=profile_values,
            uses={"kb": expert.instances.select(f"knowledge-base/{REGRESSION_KB}")},
            scope=sp.ROOT,
            reason="bind the amount-free regression-source knowledge state",
        )
        bad_answer = serving.ask(
            question=QUESTION,
            end_user_id="walkthrough-regression-source",
            profile="walkthrough-regression-source",
            bridge=bridge,
            model_provider=provider(),
        )
        _require_regression_source(bad_answer.answer)
        expert.instances.create(
            kind="test-set",
            name="handbook-goldens",
            using="handbook-agent",
            values=profile_values,
            uses={"kb": expert.instances.select(f"knowledge-base/{kb_name}")},
            scope=sp.ROOT,
            reason="birth the walkthrough regression set",
        )

        print("\n## Read the corrected surface")
        # One query grammar serves every list surface and sidebar count.
        instances = operator.query(RecordFilter(record="instance"))
        knowledge_bases = operator.query(
            RecordFilter(record="instance", kind="knowledge-base")
        )
        if instances.count != len(operator.instances.list()):
            raise RuntimeError("query instance count disagrees with the registry")
        # The kind's shape is declared data, minted at registration.
        if operator.kind("knowledge-base").family != "state-backed":
            raise RuntimeError("knowledge-base kind manifest lost its family")
        print(
            f"Instances: {instances.count} total, "
            f"{knowledge_bases.count} knowledge bases"
        )

        try:
            agent.propose_golden(
                instance="handbook-goldens",
                source_trace_id=bad_answer.trace_id,
                expected_answer=EXPECTED_ANSWER,
                reason="retain the missing amount as a regression case",
            )
        except ApprovalRequired as parked:
            golden_proposal = parked.decision  # typed: the parked Decision itself
        else:
            raise RuntimeError("Golden proposal did not return an AARP park envelope")
        print(f"Agent proposal: golden admission {golden_proposal.id}")
        # The proposal reaches the human as one typed review item, not raw JSON.
        review = expert.pending()
        golden_item = next(
            item for item in review if item.decision == golden_proposal.id
        )
        print(f"Pending review: {golden_item.sentence}")
        print(
            "Options: "
            + ", ".join(
                f"{option.name} ({option.effect})" for option in golden_item.options
            )
        )
        admitted = expert.instances.select("test-set/handbook-goldens").decide(
            golden_item.decision,
            option="approve",
            reason="human admits the exact proposed regression case",
        )
        print(f"Human apply: handbook-goldens@v{admitted.version}")

        upload = run_upload(
            expert.instances.select("knowledge-base/handbook-kb"),
            using="runbook-ingest",
            filename=f"{DOCUMENT_TITLE}.pdf",
            content=text_pdf_bytes(
                [
                    f"{DOCUMENT_TITLE}. File an incident review before approval. "
                    "The standard remedy is Service credit 5 USD/seat by EOD. Goodwill waiver."
                ]
            ),
            meta={"station": "Ops"},
            reason="ingest the SLA runbook",
            bridge=bridge,
        )
        if upload.status != "applied":
            raise RuntimeError("the SLA runbook upload was not applied")

        print("\n## Reachable retrieval")
        # Capabilities are explored against the instance's live indexes, never
        # declared: with one index, hybrid retrieval renders disabled, not missing.
        capabilities = operator.explore(
            runnable="kb-retrieval", instance="knowledge-base/handbook-kb"
        )
        strategy = next(
            parameter
            for parameter in capabilities.parameters
            if parameter.path == "strategy"
        )
        if strategy.options != ["single", "hybrid"] or strategy.reachable != ["single"]:
            raise RuntimeError(
                "single-index KB should reach single retrieval with hybrid disabled"
            )
        print(
            f"Strategy vocabulary {strategy.options}; reachable now {strategy.reachable}"
        )

        judge = operator.runnables.register(
            "handbook-judge", space=handbook_judge_space
        )
        release_runnable = operator.runnable(
            "handbook-agent", space=handbook_agent_space
        )
        release_values = (
            {"retrieval_limit": 1, "use_citations": True},
            {"retrieval_limit": 2, "use_citations": True},
        )
        releases: list[Manifest] = []
        evaluations = []
        for label, values in zip(("A", "B"), release_values, strict=True):
            evaluation = serving.evaluate(
                target_values=values,
                test_set_version=admitted.id,
                judge=judge,
                judge_values={"mode": "handbook-contains"},
                profile="demo-workspace",
                bridge=bridge,
                model_provider=provider(),
            )
            _require_single_passing_evaluation(
                passed=evaluation.aggregates[0].passed,
                total=evaluation.aggregates[0].total,
            )
            release = release_runnable.seal(
                profile="demo-workspace",
                values=values,
                reason=f"seal release {label} from its exact evaluated resolution",
            )
            evaluations.append(evaluation)
            releases.append(release)
            print(
                f"Release {label}: {release.id} "
                f"({evaluation.aggregates[0].passed}/{evaluation.aggregates[0].total} passed)"
            )

        release_a, release_b = releases
        evaluation_a, evaluation_b = evaluations

        print("\n## Ship, change, and rollback")
        first = agent.propose_live(
            name=DEPLOYMENT,
            release=release_a.id,
            evidence=[evaluation_a.trace_id],
            reason="agent proposal to ship release A",
        )
        print(f"Agent proposal: None -> release A ({first.id})")
        operator.decide(first, option="set-live", reason="human apply release A")
        print("Human apply: None -> release A")

        second = agent.propose_live(
            name=DEPLOYMENT,
            release=release_b.id,
            evidence=[evaluation_b.trace_id],
            reason="agent proposal to ship release B",
        )
        print(f"Agent proposal: release A -> release B ({second.id})")
        operator.decide(second, option="set-live", reason="human apply release B")
        print("Human apply: release A -> release B")

        rollback = agent.propose_live(
            name=DEPLOYMENT,
            release=release_a.id,
            evidence=[evaluation_a.trace_id],
            reason="agent proposal to rollback to release A",
        )
        print(f"Rollback agent proposal: release B -> release A ({rollback.id})")
        operator.decide(
            rollback, option="set-live", reason="human apply rollback to release A"
        )
        print("Human apply rollback: release B -> release A")

        print("\n## Live answer")
        answer = serving.ask_live(
            deployment=DEPLOYMENT,
            question=QUESTION,
            end_user_id="walkthrough-live-user",
            bridge=bridge,
            model_provider=provider(),
        )
        _require_stable_fact(answer.answer)
        live = operator.live(DEPLOYMENT)
        if live.release is None:
            raise RuntimeError(f"{DEPLOYMENT} is off; rollback left nothing live")
        if live.release.id != release_a.id or live.decision != rollback.id:
            raise RuntimeError("rollback did not restore release A as live")
        print(f"Live answer: {answer.answer}")
        print(f"Trace ID: {answer.trace_id}")
        print(f"sp.live-by: {live.decision}")

        print("\n## Trace-back")
        print(operator.trace_back(answer.trace_id, bridge=bridge).markdown)
    finally:
        if gate_process is not None and gate_process.poll() is None:
            gate_process.terminate()
            gate_process.wait(timeout=10)


def main() -> None:
    args = _parse_args()
    _require_environment(deterministic_model=args.deterministic_model)
    _run(args)


if __name__ == "__main__":
    main()
