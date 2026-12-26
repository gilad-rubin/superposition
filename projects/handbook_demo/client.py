"""Typed handbook client and project-owned execution adapters."""

from __future__ import annotations

import base64
import json
from collections.abc import Callable, Mapping
from typing import Any, Protocol

from agents import Agent, ModelProvider, RunConfig, Runner, ToolExecutionConfig

from projects.handbook_demo.records import (
    HandbookReleaseState,
    HandbookTraceback,
    Document,
    NamedIndex,
    PreparedIndexWrite,
    PreparedUpload,
    SearchHit,
    Upload,
)
from sp.api import (
    Credential,
    InstanceHandle,
    RegisteredRunnable,
    Session,
    World,
)
from sp.errors import Conflict, NotFound
from sp.bridge import PhoenixBridge
from sp.records import (
    AgentRun,
    Decision,
    Evaluation,
    EvaluationCase,
    Exploration,
    Instance,
    Json,
    JudgeVerdict,
    Manifest,
    MetricCell,
    Runnable,
    SetLiveProposal,
    TransitionReceipt,
)


class AgentComposition(Protocol):
    agent: Agent[Any]
    knowledge_base: str
    index: str
    retrieval_limit: int
    composed_from: tuple[str, ...]


def reachable_capabilities(
    session: HandbookSession, instance: Instance
) -> dict[str, list[Any]]:
    """The handbook Host's own answer to "what can THIS instance reach now?".

    Capabilities are read from live state, never declared in a manifest: the
    reachable indexes are the names actually prepared, and hybrid retrieval
    becomes reachable only once a second index exists to combine. Adding an
    index widens the reachable set with zero manifest edits.

    This is Host knowledge, so it lives in the Host and is PASSED to
    ``RegisteredRunnable.explore`` (ADR 0009: the joints are data). The Gate
    neither computes it nor knows the word "index".
    """
    if instance.kind != "knowledge-base":
        return {}
    names = [item.name for item in session.list_indexes(instance.name)]
    strategies: list[Any] = ["single"]
    if len(names) >= 2:
        strategies.append("hybrid")
    return {"index": list(names), "strategy": strategies}


class HandbookSession(Session):
    """A generic Session plus the handbook project's real record surfaces."""

    def __init__(
        self,
        world: World,
        credential: Credential,
        *,
        _expected_instance_versions: Mapping[str, str] | None = None,
        _release_searches: Mapping[str, str] | None = None,
    ) -> None:
        # Sessions are frozen (Session.__setattr__ raises); project-private
        # state rides the same object.__setattr__ door the base uses.
        object.__setattr__(
            self,
            "_expected_instance_versions",
            dict(_expected_instance_versions or {}),
        )
        object.__setattr__(self, "_release_searches", dict(_release_searches or {}))
        super().__init__(world, credential)

    def _runnable_handle(
        self, record: Runnable, space: Callable[..., Any]
    ) -> HandbookRunnable:
        return HandbookRunnable(session=self, record=record, space=space)

    def runnable(self, name: str, *, space: Callable[..., Any]) -> HandbookRunnable:
        runnable = super().runnable(name, space=space)
        assert isinstance(runnable, HandbookRunnable)
        return runnable

    def record_upload(
        self,
        handle: InstanceHandle,
        *,
        prepared: PreparedUpload,
        reason: str,
    ) -> Upload:
        if handle.instance.kind != "knowledge-base":
            raise Conflict(
                f"upload recording requires a knowledge-base instance, got {handle.address!r}"
            )
        declaration = self.kind(handle.instance.kind)
        expected_meta = {"station": "str"}
        if declaration.meta != expected_meta:
            raise Conflict(
                f"kind {declaration.kind!r} upload meta declaration must be "
                f"{expected_meta!r}, got {declaration.meta!r}"
            )
        station = prepared.meta.station
        return Upload.model_validate(
            self._request(
                "POST",
                f"/instances/{handle.instance.name}/uploads",
                json={
                    "filename": prepared.filename,
                    "content_base64": base64.b64encode(prepared.content).decode(
                        "ascii"
                    ),
                    "station": station,
                    "reason": reason,
                    "resolution": prepared.resolution,
                    "trace_id": prepared.trace_id,
                    "index_rows": [
                        row.model_dump(mode="json") for row in prepared.index_rows
                    ],
                    "selection": handle.write_pin.model_dump(mode="json"),
                },
            )
        )

    def record_index(
        self,
        handle: InstanceHandle,
        *,
        prepared: PreparedIndexWrite,
        reason: str,
    ) -> NamedIndex:
        if handle.instance.kind != "knowledge-base":
            raise Conflict(
                f"index recording requires a knowledge-base instance, got {handle.address!r}"
            )
        return NamedIndex.model_validate(
            self._request(
                "POST",
                f"/instances/{handle.instance.name}/indexes",
                json={
                    "name": prepared.name,
                    "reason": reason,
                    "resolution": prepared.resolution,
                    "trace_id": prepared.trace_id,
                    "index_rows": [
                        row.model_dump(mode="json") for row in prepared.index_rows
                    ],
                    "selection": handle.write_pin.model_dump(mode="json"),
                },
            )
        )

    def list_documents(self, instance: str) -> list[Document]:
        return [
            Document.model_validate(row)
            for row in self._request("GET", f"/instances/{instance}/documents")
        ]

    def list_uploads(self, instance: str) -> list[Upload]:
        return [
            Upload.model_validate(row)
            for row in self._request("GET", f"/instances/{instance}/uploads")
        ]

    def get_document(self, instance: str, document_id: str) -> Document:
        return Document.model_validate(
            self._request("GET", f"/instances/{instance}/documents/{document_id}")
        )

    def explore(
        self,
        *,
        runnable: str,
        instance: str,
        values: Json | None = None,
    ) -> Exploration:
        """The handbook Host's explore command: the SDK's one exploration,
        fed this Host's own reachable capabilities.

        A Host Command, not a Gate verb (CONTEXT): it mints nothing, runs in
        this process, and reads records the Gate serves.
        """
        selected = self.instances.select(instance)
        return self.runnables[runnable].explore(
            selected,
            values=values,
            reachable=reachable_capabilities(self, selected.instance),
        )

    def list_indexes(self, instance: str) -> list[NamedIndex]:
        return [
            NamedIndex.model_validate(row)
            for row in self._request("GET", f"/instances/{instance}/indexes")
        ]

    def search(
        self,
        instance: str,
        *,
        query: str,
        index: str,
        limit: int = 5,
        pin_run: bool = True,
    ) -> list[SearchHit]:
        release = self._release_searches.get(instance)
        if release is not None:
            return [
                SearchHit.model_validate(row)
                for row in self._request(
                    "POST",
                    f"/releases/{release}/search",
                    json={"query": query, "limit": limit},
                )
            ]
        request: Json = {"query": query, "index": index, "limit": limit}
        expected = self._expected_instance_versions.get(instance) if pin_run else None
        if expected is not None:
            request["expected_instance_version"] = expected
        return [
            SearchHit.model_validate(row)
            for row in self._request(
                "POST", f"/instances/{instance}/search", json=request
            )
        ]

    def _expect_instance_version(self, instance: str, version: str) -> HandbookSession:
        return HandbookSession(
            self._world,
            self._credential,
            _expected_instance_versions={
                **self._expected_instance_versions,
                instance: version,
            },
            _release_searches=self._release_searches,
        )

    def _search_release(self, instance: str, release: str) -> HandbookSession:
        return HandbookSession(
            self._world,
            self._credential,
            _expected_instance_versions=self._expected_instance_versions,
            _release_searches={**self._release_searches, instance: release},
        )

    def propose_live(
        self,
        *,
        name: str,
        release: str,
        evidence: list[str],
        reason: str,
    ) -> Decision:
        return Decision.model_validate(
            self._request(
                "POST",
                f"/deployments/{name}/proposals",
                json={"release": release, "evidence": evidence, "reason": reason},
            )
        )

    def trace_back(self, trace_id: str, *, bridge: PhoenixBridge) -> HandbookTraceback:
        trace = bridge.wait_for_trace(trace_id=trace_id, timeout=3)
        root = next(span for span in trace.spans if span.parent_id is None)
        live_by = root.attributes.get("sp.live-by")
        if not isinstance(live_by, str) or not live_by:
            raise Conflict("preview trace has no live-by Decision")
        answer = bridge.answer_from_trace(trace)
        resolution_pin = answer.resolution
        content_pins = answer.content
        for span in trace.spans:
            if span.attributes.get("sp.live-by") != live_by:
                raise Conflict("trace has inconsistent live-by Decision pins")

        ship = self.decision(live_by)
        if (
            ship.act != "deployments.set-live"
            or ship.status != "resolved"
            or ship.resolved_by_kind != "human"
            or ship.to_manifest is None
        ):
            raise Conflict("live-by Decision is not an applied human ship")
        application = ship.application
        if not isinstance(application, TransitionReceipt) or (
            application.from_manifest != ship.from_manifest
            or application.to_manifest != ship.to_manifest
            or application.applied_by != ship.resolved_by
        ):
            raise Conflict("live-by Decision has inconsistent exact application")
        if not isinstance(ship.proposal, SetLiveProposal):
            raise Conflict("live-by Decision has an invalid set-live proposal")
        proposed_release = ship.proposal.proposed_release
        proposed_current = ship.proposal.current_release
        evidence = ship.proposal.evidence
        if (
            proposed_release != ship.to_manifest
            or proposed_current != ship.from_manifest
        ):
            raise Conflict("live-by Decision has inconsistent exact from-to proposal")
        if not (
            isinstance(evidence, list)
            and evidence
            and all(isinstance(item, str) for item in evidence)
        ):
            raise Conflict("live-by Decision has no ordered evaluation evidence")

        release = self.resolve(ship.to_manifest)
        if release.role != "release":
            raise Conflict("live-by Decision does not target a release")
        state = HandbookReleaseState.model_validate(release.state)
        exact_provenance = [(edge.relation, edge.target) for edge in release.provenance]
        if exact_provenance != [
            ("resolution", resolution_pin),
            ("content", content_pins[0]),
            ("content", content_pins[1]),
        ]:
            raise Conflict("trace pins are inconsistent with release provenance")
        if state.content != content_pins:
            raise Conflict("trace content is inconsistent with release state")
        resolution = self.resolve(resolution_pin)
        if resolution.role != "resolution":
            raise Conflict("trace resolution pin is not a resolution manifest")
        knowledge_base = self.resolve(content_pins[0])
        profile = self.resolve(content_pins[1])
        documents = [
            Document.model_validate(row)
            for row in self._request("GET", f"/releases/{release.id}/documents")
        ]
        return HandbookTraceback(
            trace_id=trace.trace_id,
            resolution=resolution,
            release=release,
            content=content_pins,
            ship_decision=ship,
            evidence=evidence,
            knowledge_base=knowledge_base,
            profile=profile,
            documents=documents,
        )


class HandbookRunnable(RegisteredRunnable):
    session: HandbookSession

    def seal(
        self,
        *,
        profile: str,
        reason: str,
        values: Json | None = None,
    ) -> Manifest:
        return Manifest.model_validate(
            self.session._request(
                "POST",
                f"/runnables/{self.runnable.name}/seal",
                json={
                    "profile": profile,
                    "values": values,
                    "reason": reason,
                },
            )
        )

    def _profile_binding(
        self, profile: str, values: Json | None
    ) -> tuple[Manifest, InstanceHandle, Json]:
        """Read one serving profile: its current version, the knowledge base it
        was born bound to, and the values it configures.

        The profile names its KB by BINDING it at birth, so the name can never
        drift into a phantom. Serving follows that instance forward — the KB is
        selected at its CURRENT version (track semantics), not frozen at the
        version the profile happened to be born against.
        """
        try:
            selected = self.session.instances.select(f"product-variant/{profile}")
        except NotFound:
            raise NotFound(
                f"profile instance is not registered: {profile!r}"
            ) from None
        profile_version = selected.version
        profile_resolution = self.session.resolve(profile_version.birth_resolution)
        if profile_resolution.role != "resolution":
            raise Conflict("profile birth pin is not a resolution manifest")
        born_against = profile_resolution.uses.get("kb")
        if born_against is None:
            raise Conflict(f"profile binds no knowledge base: {profile!r}")
        knowledge_base = self.session.resolve(born_against).as_instance_version()
        return (
            profile_version,
            self.session.instances.select(knowledge_base.ref),
            {
                **profile_resolution.defaulted,
                **profile_resolution.chosen,
                **(values or {}),
            },
        )

    def ask(
        self,
        *,
        question: str,
        end_user_id: str,
        profile: str,
        bridge: PhoenixBridge,
        values: Json | None = None,
        model_provider: ModelProvider | None = None,
    ) -> AgentRun:
        profile_version, kb, profile_values = self._profile_binding(profile, values)
        # The named index is a query-time value, so it is checked against the
        # selected KB BEFORE the identity is minted: a missing or stale index
        # refuses without recording a configuration that could never run.
        index = profile_values["index"]
        selected_index = next(
            (
                item
                for item in self.session.list_indexes(kb.instance.name)
                if item.name == index
            ),
            None,
        )
        if selected_index is None or selected_index.instance_version != kb.pin:
            raise Conflict(f"profile refers to missing or stale index {index!r}")
        configured = self.configure(values=profile_values, uses={"kb": kb})
        composition = configured.runtime
        if not isinstance(composition.agent, Agent):
            raise TypeError("registered serving space must construct an SDK Agent")
        content = [kb.pin, profile_version.id]
        # Kept on purpose: configure() froze the KB version at MINT time, and
        # the KB can advance between the mint and the run. This pins the run
        # itself to the version the identity names.
        run_gate = self.session._expect_instance_version(
            composition.knowledge_base, kb.pin
        )
        return self._execute_agent(
            composition=composition,
            resolution=configured.resolution.id,
            content=content,
            question=question,
            end_user_id=end_user_id,
            bridge=bridge,
            model_provider=model_provider,
            run_gate=run_gate,
        )

    def ask_live(
        self,
        *,
        deployment: str,
        question: str,
        end_user_id: str,
        bridge: PhoenixBridge,
        model_provider: ModelProvider | None = None,
    ) -> AgentRun:
        live = self.session.live(deployment)
        release = live.release
        if release is None:
            # Taken off by decision — the name exists, nothing serves it.
            raise Conflict(
                f"deployment {deployment!r} is off: decision {live.decision} "
                "took it off and no release has been set live since"
            )
        self.session._request("GET", f"/releases/{release.id}/verify")
        state = HandbookReleaseState.model_validate(release.state)
        # A live Host reconstructs the runtime the applied Decision selected —
        # code, values AND the sealed KB binding are verified against the
        # registered space, and no second identity is minted.
        configured = self.replay(state.resolution)
        resolution = configured.resolution
        composition = configured.runtime
        if not isinstance(composition.agent, Agent):
            raise TypeError("registered serving space must construct an SDK Agent")
        if composition.index != state.prepared_index.name:
            raise Conflict(
                "release runtime index does not match its retained preparation"
            )
        knowledge_base = self.session.resolve(state.content[0])
        if composition.knowledge_base != knowledge_base.subject:
            raise Conflict(
                "release runtime knowledge base does not match its content pin"
            )
        run_gate = self.session._search_release(composition.knowledge_base, release.id)
        return self._execute_agent(
            composition=composition,
            resolution=resolution.id,
            content=state.content,
            question=question,
            end_user_id=end_user_id,
            bridge=bridge,
            model_provider=model_provider,
            run_gate=run_gate,
            live_by=live.decision,
        )

    def _execute_agent(
        self,
        *,
        composition: AgentComposition,
        resolution: str,
        content: list[str],
        question: str,
        end_user_id: str,
        bridge: PhoenixBridge,
        model_provider: ModelProvider | None,
        run_gate: HandbookSession,
        live_by: str | None = None,
    ) -> AgentRun:
        composed_from = list(composition.composed_from)
        provider_name = (
            f"{type(model_provider).__module__}.{type(model_provider).__qualname__}"
            if model_provider is not None
            else None
        )
        trace_inputs = {"question": question, "end_user_id": end_user_id}
        with bridge.stamp(
            f"{self.runnable.name}.run",
            resolution=resolution,
            content=content,
            inputs=trace_inputs,
            end_user_id=end_user_id,
            composed_from=composed_from,
            model_provider=provider_name,
            live_by=live_by,
        ) as root_span:
            with bridge.stamp(
                f"{self.runnable.name}.agent",
                resolution=resolution,
                content=content,
                inputs=trace_inputs,
                end_user_id=end_user_id,
                composed_from=composed_from,
                model_provider=provider_name,
                live_by=live_by,
            ):
                run_config = RunConfig(
                    tracing_disabled=True,
                    tool_execution=ToolExecutionConfig(max_function_tool_concurrency=1),
                )
                if model_provider is not None:
                    run_config.model_provider = model_provider
                hooks = bridge.run_hooks(
                    resolution=resolution,
                    content=content,
                    end_user_id=end_user_id,
                    composed_from=composed_from,
                    model_provider=provider_name,
                    live_by=live_by,
                )
                try:
                    result = Runner.run_sync(
                        composition.agent,
                        question,
                        context=run_gate,
                        hooks=hooks,
                        run_config=run_config,
                    )
                except Exception as error:
                    hooks.fail_active_tool(error)
                    raise
            if not isinstance(result.final_output, str):
                raise TypeError("handbook agent final output must be text")
            with bridge.stamp(
                f"{self.runnable.name}.result",
                resolution=resolution,
                content=content,
                inputs=trace_inputs,
                end_user_id=end_user_id,
                composed_from=composed_from,
                model_provider=provider_name,
                live_by=live_by,
            ) as result_span:
                result_span.set_attribute("output.mime_type", "text/plain")
                result_span.set_attribute("output.value", result.final_output)
            trace_id = format(root_span.get_span_context().trace_id, "032x")
        return AgentRun(
            trace_id=trace_id,
            resolution=resolution,
            content=content,
            composed_from=composed_from,
            answer=result.final_output,
        )

    def evaluate(
        self,
        *,
        target_values: Json,
        test_set_version: str,
        judge: RegisteredRunnable,
        judge_values: Json | None,
        profile: str,
        bridge: PhoenixBridge,
        model_provider: ModelProvider,
        metrics: list[str] | None = None,
    ) -> Evaluation:
        metrics = metrics or ["correctness"]
        if not metrics or len(set(metrics)) != len(metrics):
            raise ValueError("evaluation metrics must be a non-empty unique list")
        test_set = self.session.test_set(test_set_version)
        if not test_set.goldens:
            raise Conflict(f"test-set version is empty: {test_set_version}")
        configured_judge = judge.configure(values=judge_values)
        judge_resolution = configured_judge.resolution
        judge_method = getattr(configured_judge.runtime, "render_verdict", None)
        if not callable(judge_method):
            raise TypeError("registered judge runtime must expose judge()")
        _profile, kb, effective_values = self._profile_binding(profile, target_values)
        target_resolution = self.configure(
            values=effective_values, uses={"kb": kb}
        ).resolution
        cases: list[EvaluationCase] = []
        for golden in test_set.goldens:
            answer = self.ask(
                question=golden.question,
                end_user_id=f"evaluation:{golden.id}",
                profile=profile,
                values=target_values,
                bridge=bridge,
                model_provider=model_provider,
            )
            if answer.resolution != target_resolution.id:
                raise Conflict("evaluation answer used a different target resolution")
            judgment = judge_method(
                expected_answer=golden.expected_answer,
                actual_answer=answer.answer,
            )
            if not isinstance(judgment, JudgeVerdict):
                raise TypeError("judge runtime must return JudgeVerdict")
            cases.append(
                EvaluationCase(
                    golden_id=golden.id,
                    question=golden.question,
                    expected_answer=golden.expected_answer,
                    actual_answer=answer.answer,
                    metrics=[
                        MetricCell(
                            metric=metric,
                            passed=judgment.passed,
                            explanation=judgment.explanation,
                        )
                        for metric in metrics
                    ],
                    answer_trace_id=answer.trace_id,
                    target_resolution=answer.resolution,
                    answer_content=answer.content,
                    population="curated",
                )
            )
        aggregates = bridge.evaluation_aggregates(cases, metrics=metrics)
        pins = {
            "resolution": target_resolution.id,
            "test_set_version": test_set_version,
            "judge_resolution": judge_resolution.id,
        }
        with bridge.stamp(
            f"{self.runnable.name}.evaluation",
            resolution=target_resolution.id,
            content=[test_set_version],
            inputs={"case_ids": aggregates[0].case_ids, "metrics": metrics},
            judge_resolution=judge_resolution.id,
        ) as root_span:
            for case in cases:
                with bridge.stamp(
                    f"{self.runnable.name}.evaluation.case",
                    resolution=target_resolution.id,
                    content=[test_set_version],
                    inputs={"golden_id": case.golden_id},
                    judge_resolution=judge_resolution.id,
                ) as case_span:
                    case_span.set_attribute(
                        "sp.evaluation.case",
                        json.dumps(
                            case.model_dump(mode="json"),
                            sort_keys=True,
                            separators=(",", ":"),
                            ensure_ascii=False,
                        ),
                    )
            with bridge.stamp(
                f"{self.runnable.name}.evaluation.result",
                resolution=target_resolution.id,
                content=[test_set_version],
                inputs=pins,
                judge_resolution=judge_resolution.id,
            ) as result_span:
                result_span.set_attribute(
                    "sp.evaluation.cases",
                    json.dumps(
                        [case.model_dump(mode="json") for case in cases],
                        sort_keys=True,
                        separators=(",", ":"),
                        ensure_ascii=False,
                    ),
                )
                result_span.set_attribute(
                    "sp.evaluation.aggregate",
                    json.dumps(
                        [aggregate.model_dump(mode="json") for aggregate in aggregates],
                        sort_keys=True,
                        separators=(",", ":"),
                        ensure_ascii=False,
                    ),
                )
            trace_id = format(root_span.get_span_context().trace_id, "032x")
        return bridge.evaluation(trace_id)
