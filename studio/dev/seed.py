"""Build and serve the Studio dev world (U6): one seeded, fully keyless Gate.

One gate world seeded PER PROCESS by the deterministic walkthrough's call
sequence (scripts/walkthrough.py is the template; the golden handbook world
builder in tests/test_slice4.py is the short form) plus enough density to
fill every Studio screen: a few KBs with documents,
two serving profiles, a test set, parked decisions, and a page of recorded
runs.

Identity: API keys are
hash-only server-side and delivered exactly once, so no key file exists to
re-enter an old world with. The seeder therefore refuses a stale data dir,
births a fresh world, and holds the ActorCreated receipts in an in-memory
{actor name -> Credential} ledger that the DevChatDoor impersonates from —
no key files, no new server routes (ADR 0006: the sp:// address stays the
only coupling; the ledger lives in the one process that seeded the cast).

Physics honored: ingestion runs host-side
through the HandbookSession client with the tests' InMemoryBridge. The SAME
bridge object is handed to the gate app, whose /traces seam (U10) serves
exactly what it recorded. Traces are RAM-only, and now so is the credential
ledger: a restart re-seeds a fresh world instead of pretending an old one
is still enterable.

Usage:
    uv run python studio/dev/seed.py                # seed + serve on :8787
    uv run python studio/dev/seed.py --seed-only    # build the world, exit
The server mounts studio/dist at / when a build exists (G14-2: the gate
serves the Studio in dev), so login links land on the app directly.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import threading
import time
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT))

import httpx  # noqa: E402
import uvicorn  # noqa: E402
from fastapi import HTTPException, Request as HttpRequest  # noqa: E402
from pydantic import BaseModel, ConfigDict  # noqa: E402
from agents import (  # noqa: E402
    Model,
    ModelProvider,
    ModelResponse,
    ModelTracing,
    Usage,
)
from openai.types.responses import (  # noqa: E402
    ResponseFunctionToolCall,
    ResponseOutputMessage,
    ResponseOutputText,
)
from fastapi.responses import FileResponse  # noqa: E402

from projects.handbook_demo import (  # noqa: E402
    HandbookSession,
    handbook_agent_space,
    handbook_judge_space,
    demo_qa_space,
    kb_retrieval_space,
    load_serving_profile,
    runbook_ingest_space,
    split_serving_profile,
    synthetic_2026_pdf,
    text_pdf_bytes,
)
from projects.handbook_demo.gate import create_app  # noqa: E402
from projects.handbook_demo.store import KnowledgeBaseStore  # noqa: E402
from scripts.handbook_demo_loop import search, upload as run_upload  # noqa: E402
from studio.dev.creation_host import (  # noqa: E402
    CREATE_KNOWLEDGE_BASE,
    SEEDED_BUCKET,
    SEEDED_COMPATIBLE_INDEX,
    SEEDED_MODEL,
    DevResources,
    attach_creation_host,
    create_instance,
    create_knowledge_base_space,
)
import sp  # noqa: E402
from sp.api import ActorCreated, Credential  # noqa: E402
from sp.errors import ApprovalRequired, NotFound, SpError  # noqa: E402
from sp.gate import SESSION_COOKIE, init_gate, login_url  # noqa: E402
from sp.records import (  # noqa: E402
    Actor,
    AgentRun,
    Exploration,
    InstanceVersion,
)
from sp.store import GateRefusal, GateStore  # noqa: E402
from hypergraph import SyncRunner  # noqa: E402
from sp.local import InMemoryBridge  # noqa: E402

CORPUS = REPO_ROOT / "projects/handbook_demo/corpus"
DEFAULT_DATA_DIR = REPO_ROOT / ".sp/studio-dev"
STUDIO_DIST = REPO_ROOT / "studio/dist"

RUNNABLE_SPACES = {
    "runbook-ingest": runbook_ingest_space,
    "handbook-agent": handbook_agent_space,
    "kb-retrieval": kb_retrieval_space,
    "handbook-judge": handbook_judge_space,
    # The words/phrases branch fixture (U12) and a graph the Library can
    # visualize (U14); its runs record real traces for U10's events pane.
    "demo-qa": demo_qa_space,
    CREATE_KNOWLEDGE_BASE: create_knowledge_base_space,
}


class EvidenceGroundedModel(Model):
    """The dev world's deterministic model.

    Turn 1 calls the agent's retrieval tool with the user's question; turn 2
    derives the answer from the ACTUAL retrieved evidence. The recorded run,
    its trace, and the rendered reply therefore stay physically honest: a
    different KB pin retrieves different evidence and the answer CHANGES —
    the U11 falsifier's outcome, with zero network. With OPENAI_API_KEY set,
    the real provider serves instead (see dev_model_provider).
    """

    def __init__(self) -> None:
        self.turn = 0

    async def get_response(
        self,
        system_instructions: str | None,
        input: str | list[dict[str, Any]],
        model_settings: Any,
        tools: list[Any],
        output_schema: Any,
        handoffs: list[Any],
        tracing: ModelTracing,
        *,
        previous_response_id: str | None,
        conversation_id: str | None,
        prompt: Any | None,
    ) -> ModelResponse:
        del system_instructions, model_settings, output_schema, handoffs
        del tracing, previous_response_id, conversation_id, prompt
        self.turn += 1
        # Odd turns call the retrieval tool; even turns answer from its
        # output — evaluate() reuses one provider across every golden's ask,
        # so parity (not a one-shot counter) keeps each ask a 2-turn pair.
        if self.turn % 2 == 1:
            question = _last_user_text(input)
            return ModelResponse(
                output=[
                    ResponseFunctionToolCall(
                        arguments=json.dumps({"query": question}),
                        call_id="dev_retrieve_1",
                        name=tools[0].name,
                        type="function_call",
                    )
                ],
                usage=Usage(),
                response_id=None,
            )
        assert isinstance(input, list)
        evidence = next(
            str(item["output"])
            for item in input
            if item.get("type") == "function_call_output"
        )
        source = re.search(r"Source: (.+), page (\d+)", evidence)
        if source is None:
            answer = "No handbook evidence was retrieved from the bound knowledge base."
        else:
            first_line = next(
                (
                    line.strip()
                    for line in evidence.splitlines()
                    if line.strip()
                    and not line.startswith(
                        ("Source:", "Document id:", "Station:", "Evidence:")
                    )
                ),
                "",
            )
            answer = (
                f"According to {source.group(1)}, page {source.group(2)}: "
                f"{first_line[:220]}"
            )
        return ModelResponse(
            output=[
                ResponseOutputMessage(
                    id="dev_message_1",
                    content=[
                        ResponseOutputText(
                            annotations=[], text=answer, type="output_text"
                        )
                    ],
                    role="assistant",
                    status="completed",
                    type="message",
                )
            ],
            usage=Usage(),
            response_id=None,
        )

    def stream_response(self, *args: Any, **kwargs: Any) -> AsyncIterator[Any]:
        async def empty() -> AsyncIterator[Any]:
            if False:  # pragma: no cover - typing aid
                yield None

        return empty()


def _last_user_text(input: str | list[dict[str, Any]]) -> str:
    if isinstance(input, str):
        return input
    for item in reversed(input):
        if item.get("role") == "user":
            content = item.get("content")
            if isinstance(content, str):
                return content
            if isinstance(content, list):
                for part in content:
                    text = part.get("text") if isinstance(part, dict) else None
                    if isinstance(text, str):
                        return text
    raise ValueError("no user question found in the model input")


class EvidenceGroundedProvider(ModelProvider):
    """One model instance per provider: get_model is called every turn and
    the model's turn counter must survive across the run's turns. Construct
    a fresh provider per ask/evaluate call."""

    def __init__(self) -> None:
        self.model = EvidenceGroundedModel()

    def get_model(self, model_name: str | None) -> Model:
        del model_name
        return self.model


def dev_model_provider() -> ModelProvider | None:
    """None (the SDK's real OpenAI provider) when a key is configured."""
    if os.environ.get("OPENAI_API_KEY"):
        return None
    return EvidenceGroundedProvider()


class ChatRequest(BaseModel):
    """U11's chat body, moved here with its route: chat is a dev-host
    door, not a Gate concern."""

    model_config = ConfigDict(extra="forbid")

    target: str
    question: str
    values: dict[str, object] | None = None


class DevChatDoor:
    """U11's chat door, dev posture (G14-3): a THIN entry over the SAME
    host-side `HandbookRunnable.ask()` the walkthrough and tests use.

    The door authenticates the runnable call with the ACTING actor's own
    credential from the seed-time ledger, so the minted resolution is
    genuinely stamped with that actor's identity and lineage — never a
    service account. Keys are hash-only server-side and delivered once, so
    the ledger of ActorCreated receipts held by the process that seeded the
    cast is the ONLY place this impersonation can come from (no key files,
    no new server routes). Replies are the recorded run's
    actual output; the trace lands on the shared bridge and feeds the U10
    events pane.
    """

    runnable = "handbook-agent"

    def __init__(
        self,
        *,
        gate_url: str,
        data_dir: Path,
        credentials: dict[str, Credential],
        bridge: InMemoryBridge,
        provider_factory=dev_model_provider,
    ) -> None:
        self.gate_url = gate_url
        self.data_dir = data_dir
        # {actor name -> Credential}: the seed-time ledger. Mutated once,
        # when seeding completes (the cast is born with the world).
        self.credentials = credentials
        self.bridge = bridge
        self.provider_factory = provider_factory

    def targets(self) -> list[str]:
        """The instances this door can serve: the agent-shaped profiles."""
        return [
            f"{item.kind}/{item.name}"
            for item in GateStore(self.data_dir).list_instances()
            if item.kind == "product-variant"
        ]

    def ask(self, actor, *, target: str, question: str, values=None):
        # Review R2: the posture is SERVER-enforced, never a UI hint — a
        # target outside the advertised allowlist refuses before any parsing.
        if target not in self.targets():
            raise ValueError(
                f"target {target!r} is not served by this chat door; the "
                "servable targets are exactly its advertised posture"
            )
        credential = self.credentials.get(actor.name)
        if credential is None:
            reason = (
                f"the dev chat door holds no credential for actor "
                f"{actor.name!r}; runs must be stamped with the acting "
                "actor's own lineage"
            )
            raise GateRefusal(
                reason,
                context={
                    "reason": reason,
                    "actor": actor.id,
                    "act": "chat.ask",
                    "scope": "sp://scope/root",
                    "missing": "seed-time credential",
                },
            )
        profile = target.split("/", 1)[1]
        with sp.connect(self.gate_url, bridge=self.bridge) as world:
            client = HandbookSession(world, credential)
            serving = client.runnable(self.runnable, space=handbook_agent_space)
            try:
                return serving.ask(
                    question=question,
                    end_user_id=actor.id,
                    profile=profile,
                    # Review R1: the caller's edited values pin this run's
                    # resolution — the recorded run carries exactly what the
                    # user submitted, or the space refuses them loudly.
                    values=values,
                    bridge=self.bridge,
                    model_provider=self.provider_factory(),
                )
            except SpError as error:
                # The route's honest 409 path — bad values, stale indexes, …
                raise ValueError(str(error)) from error


def dev_data_dir(path: Path) -> Path:
    """Resolve a seed target, refusing writes outside the Studio dev world."""
    resolved = path.resolve()
    root = DEFAULT_DATA_DIR.resolve()
    if not resolved.is_relative_to(root):
        raise ValueError(
            f"Studio dev seeding is confined to {root}; refused {resolved}"
        )
    return resolved


def _corpus_pdf(name: str, fallback_pages: list[str]) -> tuple[str, bytes]:
    """Prefer the sample corpus; fall back to one generated page."""
    path = CORPUS / "Ops" / name
    if path.exists():
        return name, path.read_bytes()
    return name, text_pdf_bytes(fallback_pages)


def birth_world(data_dir: Path) -> ActorCreated:
    """Initialize a FRESH gate world; the receipt is the operator's one and
    only credential delivery. Keys are hash-only server-side, so an existing
    world cannot be re-entered — refuse loudly instead of half-serving."""
    if (data_dir / "gate.db").exists():
        raise SystemExit(
            f"the studio dev world at {data_dir} already exists and its "
            "credentials were delivered once at its birth; delete the "
            f"directory (rm -rf {data_dir}) to boot a fresh dev world"
        )
    receipt = init_gate(data_dir, operator="maya")
    print(f"initialized {data_dir} · operator credential held in memory")
    return receipt


def seed(
    url: str,
    operator_receipt: ActorCreated,
    data_dir: Path,
    bridge: InMemoryBridge,
) -> dict[str, Credential]:
    """Seed the fresh world; return the cast's {actor name -> Credential}
    ledger (built here, at seed time — the only delivery of these keys)."""
    # The seeding World stays open for the seeding pass and is closed on the
    # happy path below; an error path exits the dev process anyway.
    world = sp.connect(url, bridge=bridge)
    operator = HandbookSession(world, operator_receipt.credential)
    dan = operator.actors.add(
        name="dan", kind="human", role="expert", reason="seed the studio dev cast"
    )
    noam = operator.actors.add(
        name="noam", kind="agent", role="agent", reason="seed the studio dev cast"
    )
    credentials = {
        "maya": operator_receipt.credential,
        "dan": dan.credential,
        "noam": noam.credential,
    }
    expert = HandbookSession(world, dan.credential)
    agent = HandbookSession(world, noam.credential)

    for name, space in RUNNABLE_SPACES.items():
        operator.runnables.register(name, space=space)
        print(f"registered runnable {name}")

    def create(
        kind: str,
        name: str,
        using: str,
        values=None,
        uses=None,
        reason: str = "",
    ) -> bool:
        create_instance(
            expert,
            kind=kind,
            name=name,
            using=using,
            values=values,
            uses=uses,
            reason=reason,
        )
        return True

    def upload(kb: str, filename: str, content: bytes, station: str) -> None:
        run_upload(
            expert.instances.select(f"knowledge-base/{kb}"),
            using="runbook-ingest",
            filename=filename,
            content=content,
            meta={"station": station},
            reason=f"seed document {filename}",
            bridge=bridge,
        )
        print(f"  uploaded {filename} -> {kb}")

    # --- knowledge bases with documents (Handbook, Support, Demo)
    if create("knowledge-base", "handbook-kb", "runbook-ingest"):
        name, content = _corpus_pdf(
            "Support Ops - SLA credits and escalation.pdf",
            ["SLA runbook. Service credits and pricing tables."],
        )
        upload("handbook-kb", name, content, "Ops")
        name, content = _corpus_pdf(
            "Support Ops - incident response.pdf",
            ["Incident response runbook. Acknowledge first; severity levels and paging."],
        )
        upload("handbook-kb", name, content, "Ops")
    if create("knowledge-base", "support-runbooks", "runbook-ingest"):
        upload(
            "support-runbooks",
            "desk runbooks 2026.pdf",
            text_pdf_bytes(
                [
                    "Desk runbooks 2026. Refund approval checklist: "
                    "verify customer, invoice, amount, reason, and approver before every round."
                ]
            ),
            "Desk",
        )
    if create("knowledge-base", "demo-kb", "runbook-ingest"):
        upload(
            "demo-kb",
            "demo corpus.pdf",
            text_pdf_bytes(["A small demo corpus for trying things out."]),
            "Ops",
        )

    # A knowledge base BORN through its creation operation (ADR 0013), so a
    # STATE-BACKED kind also carries a rich chosen-values config panel — its
    # declared search index, content bucket, and embedding model — instead of
    # "no configured values". Fixture data only.
    create(
        "knowledge-base",
        "beacon-kb",
        CREATE_KNOWLEDGE_BASE,
        {
            "name": "beacon-kb",
            "index_name": SEEDED_COMPATIBLE_INDEX,
            "bucket": SEEDED_BUCKET,
            "model": SEEDED_MODEL,
        },
        reason="seed a born-first knowledge base with a rich config example",
    )

    # --- serving profiles: each BINDS its KB
    kb_name, profile_values = split_serving_profile(load_serving_profile())
    handbook_kb = expert.instances.select(f"knowledge-base/{kb_name}")
    create(
        "product-variant",
        "demo-workspace",
        "handbook-agent",
        profile_values,
        uses={"kb": handbook_kb},
    )
    create(
        "product-variant",
        "support-desk",
        "handbook-agent",
        profile_values,
        uses={"kb": expert.instances.select("knowledge-base/support-runbooks")},
        reason="bind the desk serving profile to the support KB",
    )

    # --- an empty test set (goldens arrive through decisions, not seeding)
    create(
        "test-set",
        "handbook-goldens",
        "handbook-agent",
        profile_values,
        uses={"kb": handbook_kb},
    )

    # --- pending decisions (enough to fill the inbox)
    pending = {item.act for item in operator.pending()}
    if "instances.upload" not in pending:
        # A same-title collision parks a decision (the walkthrough's beat).
        upload(
            "handbook-kb",
            "Support Ops - SLA credits and escalation.pdf",
            synthetic_2026_pdf(),
            "Ops",
        )
        print("  parked the 2026-edition collision decision")
    if "instances.create" not in pending:
        try:
            agent.instances.create(
                kind="product-variant",
                name="agent-draft-profile",
                using="handbook-agent",
                values=profile_values,
                uses={"kb": handbook_kb},
                scope=sp.ROOT,
                reason="agent-proposed serving profile awaiting a human decision",
            )
        except ApprovalRequired:
            print("  parked the agent's create proposal (approval_required)")

    # --- traced runs (U10 fixture density): two demo-qa executions with
    # DIFFERENT branch values -> two resolutions, each with its own recorded
    # event sequence on the dev bridge. Traces are RAM-only: recorded
    # fresh every boot against the same content-addressed resolutions.
    # T04: the bracketless loop — configure() hands back the instrumented
    # runtime; the dev bridge is BOUND at this seeding pass's
    # sp.connect(url, bridge=…), so these runs land on it.
    demo = operator.runnable("demo-qa", space=demo_qa_space)
    SyncRunner().run(demo.configure().runtime, {"query": "check the refund amount"})
    SyncRunner().run(
        demo.configure(values={"splitter": "phrases"}).runtime,
        {"query": "ticket status | outage reports"},
    )
    print("  recorded two traced demo-qa runs on the dev bridge")

    # --- recorded agent conversations (U11/U10 fixture: real asks through
    # the host-side runnable call, traces on the shared bridge; the answers
    # are evidence-grounded — see EvidenceGroundedModel).
    serving = expert.runnable("handbook-agent", space=handbook_agent_space)
    sla_question = "What service credit does the SLA runbook specify?"
    checklist_question = "What must be verified before every refund round?"
    sla_answer = serving.ask(
        question=sla_question,
        end_user_id="studio-seed",
        profile="demo-workspace",
        bridge=bridge,
        model_provider=EvidenceGroundedProvider(),
    )
    checklist_answer = serving.ask(
        question=checklist_question,
        end_user_id="studio-seed",
        profile="support-desk",
        bridge=bridge,
        model_provider=EvidenceGroundedProvider(),
    )
    print("  recorded two handbook-agent conversations")

    # --- traced retrieval + judge runs (fills Runs & Traces).
    # Every seeded run carries a REAL recorded execution — the retrieval
    # genuinely searches the prepared KB with its composition's own index and
    # limit; the judge genuinely judges the recorded SLA answer against the
    # golden expectation. Nothing is synthesized: every run carries a real
    # trace. Re-recorded on the RAM bridge every boot: the same
    # content-addressed resolutions, fresh event sequences.
    retrieval = operator.runnable("kb-retrieval", space=kb_retrieval_space)
    kb_handle = operator.instances.select("knowledge-base/handbook-kb")
    retrieval_queries = {
        2: "service credits for SLA breaches",
        3: "service credit pricing",
        5: "incident review before credits",
        8: "refund verification steps",
    }
    for limit, query in retrieval_queries.items():
        # T04: capture is the explicit bracket for silent engines; the host
        # executes, sp only stamps. Needs the bridge bound at connect.
        retrieval_configured = retrieval.configure(values={"limit": limit})
        composition = retrieval_configured.runtime
        with retrieval_configured.capture(
            inputs={"query": query},
            reason="seed a traced retrieval run",
        ) as run:
            run.complete(
                {
                    "hits": [
                        {
                            "document_id": hit.document_id,
                            "title": hit.title,
                            "page_number": hit.page_number,
                            "score": hit.score,
                        }
                        for hit in search(
                            kb_handle,
                            query=query,
                            index=composition.index,
                            limit=composition.limit,
                        )
                    ]
                }
            )
    judge = operator.runnable("handbook-judge", space=handbook_judge_space)
    judge_configured = judge.configure()
    with judge_configured.capture(
        inputs={
            "expected_answer": "Service credit 5 USD/seat by end of day",
            "actual_answer": sla_answer.answer,
        },
        reason="seed a traced judgment run",
    ) as judged:
        judged.complete(
            judge_configured.runtime.render_verdict(
                expected_answer="Service credit 5 USD/seat by end of day",
                actual_answer=sla_answer.answer,
            ).model_dump(mode="json")
        )
    print("  recorded four traced retrievals and one traced judgment")

    # --- the test-set lifecycle (U14 fixture): the agent PROPOSES goldens
    # from recorded answers; a person admits one and one stays parked. Host-
    # side store call: the HTTP golden door is Phoenix-gated by env posture,
    # while the verb itself only needs an answer trace the dev bridge holds.
    gate_store = GateStore(data_dir)
    actor_ids = {actor.name: actor for actor in gate_store.list_actors()}
    test_set_pin = expert.instances.select("test-set/handbook-goldens")
    admitted = expert.test_set(test_set_pin.pin)
    if not admitted.goldens:
        parked = _propose_golden(
            gate_store,
            actor_ids["noam"],
            source=sla_answer,
            bridge=bridge,
            expected_answer="Support Ops - SLA credits and escalation",
            reason="retain the SLA credit regression case",
        )
        test_set_pin.decide(
            parked, option="approve", reason="admit the regression case"
        )
        _propose_golden(
            gate_store,
            actor_ids["noam"],
            source=checklist_answer,
            bridge=bridge,
            expected_answer="verify customer, invoice, amount, reason, and approver",
            reason="propose the refund-round checklist case",
        )
        print("  admitted one golden; one proposal left parked")

    # --- evaluations (U14 fixture): baseline vs candidate differing in
    # EXACTLY one thing — WHICH knowledge base serves, which is now the
    # profile's binding rather than a value — re-recorded on the RAM bridge
    # every boot against the same content-addressed pins.
    current_test_set = expert.instances.select("test-set/handbook-goldens")
    judge = operator.runnable("handbook-judge", space=handbook_judge_space)
    baseline_eval = serving.evaluate(
        target_values={},
        test_set_version=current_test_set.pin,
        judge=judge,
        judge_values=None,
        profile="demo-workspace",
        bridge=bridge,
        model_provider=EvidenceGroundedProvider(),
    )
    candidate_eval = serving.evaluate(
        target_values={},
        test_set_version=current_test_set.pin,
        judge=judge,
        judge_values=None,
        profile="support-desk",
        bridge=bridge,
        model_provider=EvidenceGroundedProvider(),
    )
    print("  recorded baseline + candidate evaluations on the dev bridge")

    # --- releases + the deployment pointer (U13 fixture): seal both
    # evaluated candidates; ship the baseline (a resolved tag move with
    # who/when/why); leave the candidate's set-live decision PENDING so the
    # Studio session actor can flip it — its evidence shows the regression.
    kb_store = KnowledgeBaseStore(gate_store)
    sealer = operator.runnable("handbook-agent", space=handbook_agent_space)
    baseline_release = sealer.seal(
        profile="demo-workspace", values={}, reason="seal the evaluated baseline"
    )
    candidate_release = sealer.seal(
        profile="support-desk",
        values={},
        reason="seal the support-KB candidate",
    )
    try:
        operator.resolve("demo-prod")
    except NotFound:
        shipped = kb_store.propose_live(
            actor_ids["noam"],
            name="demo-prod",
            release_id=baseline_release.id,
            evidence=[baseline_eval.trace_id],
            reason="ship the evaluated baseline",
            bridge=bridge,
        )
        operator.decide(
            shipped.id, option="set-live", reason="go live on the evaluated baseline"
        )
        print("  shipped demo-prod at the baseline release")
    pending_acts = {item.act for item in operator.pending()}
    if "deployments.set-live" not in pending_acts:
        kb_store.propose_live(
            actor_ids["noam"],
            name="demo-prod",
            release_id=candidate_release.id,
            evidence=[candidate_eval.trace_id],
            reason="propose the support-KB candidate for demo-prod",
            bridge=bridge,
        )
        print("  parked the candidate set-live decision")

    print("seed complete:")
    print(f"  instances: {len(operator.instances.list())}")
    print(f"  pending decisions: {len(operator.pending())}")
    print(f"  recorded resolutions: {len(operator.list_resolutions())}")
    world.close()
    return credentials


def _propose_golden(
    gate_store: GateStore,
    proposer,
    *,
    source,
    bridge: InMemoryBridge,
    expected_answer: str,
    reason: str,
) -> str:
    """Park one golden proposal; return the parked decision id."""
    try:
        decision = gate_store.propose_golden(
            proposer,
            instance="handbook-goldens",
            answer=bridge.answer_trace(source.trace_id),
            expected_answer=expected_answer,
            reason=reason,
        )
        return decision.id
    except GateRefusal as error:
        context = error.context or {}
        if context.get("reason") != "approval_required":
            raise
        return str(context["access_request"]["id"])


def attach_dev_doors(
    gate,
    *,
    data_dir: Path,
    bridge: InMemoryBridge,
    gate_url: str,
    credentials: dict[str, Credential] | None = None,
    chat_door: DevChatDoor | None = None,
) -> None:
    """The dev host composition's doors, attached to the gate app so their
    URLs are gate-served (U15):

      GET /dev-login            -> fresh Maya Studio session via canonical auth
      GET /graphs               -> runnables whose space builds a hypergraph
      GET /graphs/{runnable}    -> that graph's OWN visualize() HTML (G14-4)
      GET /evaluations          -> frozen Evaluation records off the bridge
      GET /evaluations/compare  -> sp.evaluation.compare_evaluations output
                                   (the ONE implementation, never re-done)
      GET /explore              -> HandbookSession.explore
      GET|POST /chat            -> the DevChatDoor

    Explore and chat are not CORE Gate routes, because that would force `sp.gate` to import a project's space module and
    instantiate it. They are Host Commands (CONTEXT), so they live here, in
    the composition that already knows both planes — the Studio bundle's
    paths are `/gate/explore` and `/gate/chat`.

    Identity: each door delegates to the gate's own /session/me over
    loopback — the one auth implementation, not a re-implementation.
    """
    from fastapi.responses import HTMLResponse, RedirectResponse

    from sp.evaluation import (
        ComparisonRefusal,
        EvaluationDependencyError,
        compare_evaluations,
    )

    ledger: dict[str, Credential] = credentials if credentials is not None else {}

    def acting_actor(request: HttpRequest) -> Actor:
        headers = {}
        if "authorization" in request.headers:
            headers["Authorization"] = request.headers["authorization"]
        if "cookie" in request.headers:
            headers["Cookie"] = request.headers["cookie"]
        try:
            response = httpx.get(f"{gate_url}/session/me", headers=headers, timeout=5.0)
        except httpx.HTTPError as error:
            # Review R8: the loopback identity dependency FAILED — this is an
            # OUTAGE (503), never "the door is absent". The studio surfaces
            # 503 as a visible error; only 404/501 read as an honest gap.
            raise HTTPException(status_code=503, detail=str(error)) from error
        if response.status_code != 200:
            raise HTTPException(status_code=401, detail="missing credential")
        return Actor.model_validate(response.json()["actor"])

    def require_identity(request: HttpRequest) -> None:
        acting_actor(request)

    def acting_session(actor: Actor):
        """A HandbookSession as the ACTING actor, from the same seed-time
        ledger DevChatDoor impersonates through — never a service account."""
        credential = ledger.get(actor.name)
        if credential is None:
            reason = (
                f"the dev host holds no credential for actor {actor.name!r}; "
                "Host Commands run as the acting actor's own lineage"
            )
            raise GateRefusal(
                reason,
                context={
                    "reason": reason,
                    "actor": actor.id,
                    "act": "host.explore",
                    "scope": "sp://scope/root",
                    "missing": "seed-time credential",
                },
            )
        return credential

    @gate.get("/dev-login", include_in_schema=False)
    def dev_login() -> RedirectResponse:
        """Enter this seeded dev world as Maya without exposing a raw key."""
        response = RedirectResponse(
            login_url(
                data_dir,
                actor="maya",
                base_url="/gate",
                next_path="/?studio-dev=1",
            ),
            status_code=303,
        )
        response.headers["Cache-Control"] = "no-store"
        return response

    graph_html: dict[str, str] = {}

    def _bound_content(name: str) -> InstanceVersion:
        """The dev world's own content for one declared binding name.

        A Space that takes content cannot be described without it. The dev
        doors therefore bind the SAME knowledge base the dev world serves,
        at its CURRENT version — never a fabricated stand-in — and a binding
        this world seeds nothing for refuses loudly rather than rendering a
        graph nobody could run.
        """
        if name != "kb":
            raise ValueError(
                f"the dev world seeds no content for the binding {name!r}; "
                "seed it before its space can be described"
            )
        knowledge_base, _values = split_serving_profile(load_serving_profile())
        return (
            GateStore(data_dir)
            .select_instance(f"knowledge-base/{knowledge_base}")
            .version
        )

    def _visualized(runnable: str) -> str | None:
        if runnable in graph_html:
            return graph_html[runnable]
        space = RUNNABLE_SPACES.get(runnable)
        if space is None:
            return None
        from hypergraph import Graph as HypergraphGraph
        from sp.mint import (
            ResolvedContentBinding,
            content_binding_declarations,
            mint_resolution,
        )

        value, _draft = mint_resolution(
            space,
            runnable=runnable,
            values=None,
            bindings=tuple(
                ResolvedContentBinding(
                    name=declaration.name,
                    snapshot=_bound_content(declaration.name),
                    source="chosen",
                )
                for declaration in content_binding_declarations(space)
            ),
        )
        if not isinstance(value, HypergraphGraph):
            return None
        import tempfile

        with tempfile.NamedTemporaryFile(suffix=".html", delete=False) as handle:
            value.visualize(filepath=handle.name)
            html = Path(handle.name).read_text(encoding="utf-8")
        Path(handle.name).unlink(missing_ok=True)
        graph_html[runnable] = html
        return html

    @gate.get("/graphs")
    def list_graphs(request: HttpRequest) -> list[str]:
        require_identity(request)
        return [name for name in RUNNABLE_SPACES if _visualized(name) is not None]

    @gate.get("/graphs/{runnable}")
    def graph(runnable: str, request: HttpRequest) -> HTMLResponse:
        require_identity(request)
        html = _visualized(runnable)
        if html is None:
            raise HTTPException(
                status_code=404,
                detail=f"runnable {runnable!r} builds no hypergraph in this world",
            )
        return HTMLResponse(html)

    @gate.get("/evaluations")
    def evaluations(request: HttpRequest) -> list[dict]:
        require_identity(request)
        return [
            bridge.evaluation(trace_id).model_dump(mode="json")
            for trace_id in bridge.evaluation_trace_ids()
        ]

    @gate.get("/evaluations/compare")
    def compare(
        baseline: str, candidate: str, metric: str, request: HttpRequest
    ) -> dict:
        require_identity(request)
        store = GateStore(data_dir)
        try:
            comparison = compare_evaluations(
                bridge.evaluation(baseline),
                bridge.evaluation(candidate),
                resolve=store.resolve,
                metric=metric,
            )
        except (ComparisonRefusal, EvaluationDependencyError, ValueError) as error:
            raise HTTPException(status_code=409, detail=str(error)) from error
        return comparison.model_dump(mode="json")

    # ------------------------------------------------------------------
    # #22 — explore, moved OUT of the core Gate. The exploration itself is
    # the SDK's one implementation (RegisteredRunnable.explore, run in this
    # Host process); this door is the HTTP posture the Studio already
    # speaks, unchanged: 404 for an unknown pair or a refused pin, 422 for
    # malformed values, 409 for anything else the space refuses.
    # ------------------------------------------------------------------

    @gate.get("/explore", response_model=Exploration)
    def explore(
        request: HttpRequest,
        runnable: str,
        instance: str,
        values: str | None = None,
    ) -> Exploration:
        actor = acting_actor(request)
        # Explore-with-pins (U12): optional JSON values pin choices so the
        # reached parameter set derives along the branches they select.
        pinned: dict[str, object] | None = None
        if values is not None:
            try:
                decoded = json.loads(values)
            except json.JSONDecodeError as error:
                raise HTTPException(
                    status_code=422, detail=f"values is not valid JSON: {error}"
                ) from error
            if not isinstance(decoded, dict):
                raise HTTPException(
                    status_code=422, detail="values must be a JSON object"
                )
            pinned = decoded
        credential = acting_session(actor)
        with sp.connect(gate_url, bridge=bridge) as world:
            client = HandbookSession(world, credential)
            try:
                return client.explore(
                    runnable=runnable, instance=instance, values=pinned
                )
            except NotFound as error:
                raise HTTPException(status_code=404, detail=str(error)) from error
            except GateRefusal:
                raise
            except ValueError as error:  # a pinned value the space refuses
                raise HTTPException(status_code=404, detail=str(error)) from error
            except Exception as error:  # a binding the instance does not carry
                raise HTTPException(status_code=409, detail=str(error)) from error

    # ------------------------------------------------------------------
    # #22 — U11's chat door, moved OUT of the core Gate with its exact
    # postures (G14-3): a THIN entry over the host-side runnable calls the
    # dev world already makes. The run it produces is RECORDED and stamped
    # with the acting actor's own lineage; the reply is that run's actual
    # output. Unconfigured => loud gap.
    # ------------------------------------------------------------------

    def live_chat_door() -> DevChatDoor:
        if chat_door is None:
            # 501 = NOT CONFIGURED (review R8): this host offers no chat
            # door — an honest, presentable gap. 503 is reserved for a
            # configured door whose dependency FAILED (an outage).
            raise HTTPException(
                status_code=501,
                detail=(
                    "no chat door is configured on this gate; the dev world "
                    "wires one over its host-side runnable calls"
                ),
            )
        return chat_door

    @gate.get("/chat")
    def chat_posture(request: HttpRequest) -> dict[str, object]:
        require_identity(request)
        door = live_chat_door()
        return {"runnable": door.runnable, "targets": door.targets()}

    @gate.post("/chat", response_model=AgentRun)
    def chat(body: ChatRequest, request: HttpRequest) -> AgentRun:
        actor = acting_actor(request)
        door = live_chat_door()
        try:
            result = door.ask(
                actor,
                target=body.target,
                question=body.question,
                values=body.values,
            )
        except ValueError as error:
            # The core Gate's @_translate(conflict=(ValueError,)) posture,
            # moved with the route: a refused target or value is a 409.
            raise HTTPException(status_code=409, detail=str(error)) from error
        if not isinstance(result, AgentRun):
            raise HTTPException(
                status_code=502, detail="chat door returned a non-run result"
            )
        return result


def build_app(
    data_dir: Path,
    bridge: InMemoryBridge,
    chat_door: DevChatDoor | None,
    gate_url: str,
    resources: DevResources | None = None,
):
    """The gate under /gate (the studio's one canonical prefix, matching the
    Vite dev proxy) + the built Studio at / with an SPA fallback (G14-2)."""
    from fastapi import FastAPI
    from fastapi.responses import RedirectResponse

    outer = FastAPI(title="Studio dev server")
    gate = create_app(data_dir)
    # U10: the dev gate HOLDS the same bridge the seeding records against —
    # /traces serves exactly what the bridge recorded (RAM-only; a restart
    # forgets, and the pane says so honestly). U11/U12: chat and explore are
    # HOST routes attached below, not Gate routes.
    gate.state.sp_trace_bridge = bridge
    attach_dev_doors(
        gate,
        data_dir=data_dir,
        bridge=bridge,
        gate_url=gate_url,
        credentials=chat_door.credentials if chat_door is not None else None,
        chat_door=chat_door,
    )
    outer.mount("/gate", gate)
    attach_creation_host(
        outer,
        resources=resources or DevResources(),
        credentials=chat_door.credentials if chat_door is not None else {},
        gate_url=gate_url,
        bridge=bridge,
    )
    if STUDIO_DIST.exists():

        @outer.get("/{full_path:path}", include_in_schema=False)
        def studio(
            full_path: str, request: HttpRequest
        ) -> FileResponse | RedirectResponse:
            if (
                not full_path
                and SESSION_COOKIE not in request.cookies
                and "studio-dev" not in request.query_params
            ):
                response = RedirectResponse("/gate/dev-login", status_code=303)
                response.headers["Cache-Control"] = "no-store"
                return response
            candidate = (STUDIO_DIST / full_path).resolve()
            if candidate.is_file() and candidate.is_relative_to(STUDIO_DIST.resolve()):
                return FileResponse(candidate)
            return FileResponse(STUDIO_DIST / "index.html")

    return outer


def main() -> None:
    parser = argparse.ArgumentParser(prog="python studio/dev/seed.py")
    parser.add_argument("--data-dir", type=Path, default=DEFAULT_DATA_DIR)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8787)
    parser.add_argument("--seed-only", action="store_true")
    args = parser.parse_args()
    try:
        data_dir = dev_data_dir(args.data_dir)
    except ValueError as error:
        parser.error(str(error))
    data_dir.parent.mkdir(parents=True, exist_ok=True)

    operator_receipt = birth_world(data_dir)

    bridge = InMemoryBridge(project_name="studio-dev")
    gate_url = f"http://{args.host}:{args.port}/gate"
    # The ledger starts empty and is filled exactly once, when seeding
    # returns the cast's credentials (built at seed time, held in memory).
    chat_door = DevChatDoor(
        gate_url=gate_url, data_dir=data_dir, credentials={}, bridge=bridge
    )
    resources = DevResources()
    server = uvicorn.Server(
        uvicorn.Config(
            build_app(data_dir, bridge, chat_door, gate_url, resources),
            host=args.host,
            port=args.port,
            log_level="warning",
        )
    )
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    url = f"http://{args.host}:{args.port}"
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        try:
            if httpx.get(f"{url}/gate/health", timeout=0.3).is_success:
                break
        except httpx.HTTPError:
            time.sleep(0.05)
    else:
        raise RuntimeError("the dev gate did not come up")

    chat_door.credentials.update(
        seed(f"{url}/gate", operator_receipt, data_dir, bridge)
    )
    seeded_index = next(
        index
        for index in KnowledgeBaseStore(GateStore(data_dir)).list_indexes("handbook-kb")
        if index.name == "default"
    )
    resources.seed_search_indexes(seeded_index)
    print(
        "  seeded Host search-index fixtures: "
        f"handbook-index ({seeded_index.dimensions}d compatible), "
        f"legacy-index ({seeded_index.dimensions + 256}d incompatible)"
    )

    if args.seed_only:
        server.should_exit = True
        thread.join(timeout=10)
        return

    print(f"\ngate + studio at {url}")
    print(f"  enter Studio as maya: {url}/gate/dev-login")
    print(
        "(vite dev? point its /gate proxy here and mint --base-url "
        "http://localhost:5173/gate)"
    )
    thread.join()


if __name__ == "__main__":
    main()
