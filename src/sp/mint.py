"""Mint resolution content through the execution-engine seam."""

from __future__ import annotations

from collections.abc import Callable, Collection, Iterator, Mapping
from dataclasses import dataclass, field
from functools import partial
from importlib import import_module
from inspect import Parameter, signature
from typing import Any, Literal, Protocol, get_args

from sp.errors import Conflict, RebuildRefused, ReplayRefused
from sp.identity import fingerprint_effective_configuration
from sp.records import (
    InstanceVersion,
    Json,
    Manifest,
    Moved,
    MovedDefault,
    ParameterKind,
    Resolution,
    ResolutionBinding,
    ResolutionDraft,
    ResolutionParameter,
    ScopeFold,
)


@dataclass(frozen=True)
class PauseOutcome:
    """Plain authority-plane data extracted from a paused engine result."""

    node: str
    payload: Any
    response_key: str


@dataclass(frozen=True)
class ContentBindingDeclaration:
    """One ``uses={}`` name declared by a Space's Python signature."""

    name: str
    required: bool


@dataclass(frozen=True)
class ResolvedContentBinding:
    """One declared content name resolved to an immutable version snapshot."""

    name: str
    snapshot: InstanceVersion | None
    source: Literal["chosen", "defaulted"]


@dataclass(frozen=True)
class RunPins:
    """Typed identity and content coordinates carried into one engine run."""

    resolution: str | None = None
    content: tuple[str, ...] = ()
    revisions: tuple[str, ...] = ()

    def overlay(self, acquired: RunPins) -> RunPins:
        return RunPins(
            resolution=acquired.resolution or self.resolution,
            content=acquired.content or self.content,
            revisions=acquired.revisions or self.revisions,
        )

    def attributes(self) -> dict[str, str | list[str]]:
        attributes: dict[str, str | list[str]] = {}
        if self.resolution is not None:
            attributes["sp.resolution"] = self.resolution
        if self.content:
            attributes["sp.content"] = list(self.content)
        if self.revisions:
            attributes["sp.revision"] = list(self.revisions)
        return attributes


@dataclass(frozen=True)
class SpaceDescriptionRequest:
    """Engine-neutral request to instantiate and describe one Space.

    ``resources`` are the Host's live objects (clients, lanes, an opened
    corpus) handed to the Space by name: they reach the instantiation and
    never its record, and identity names each one instead of reading it.

    ``retirable`` names stated values the Space may no longer read (a sealed
    build's defaults, on code that retired a setting): one it does not reach
    is dropped, never refused. Any other stated value it does not reach
    refuses, in the engine's own words.
    """

    definition: Callable[..., Any]
    values: Json | None
    bindings: tuple[ResolvedContentBinding, ...]
    resources: Mapping[str, Any] = field(default_factory=dict)
    retirable: frozenset[str] = frozenset()


@dataclass(frozen=True)
class IdentityPayload:
    """Engine-neutral facts produced by describing one Space."""

    runtime: Any
    input_signature: dict[str, str]
    code_digest: str
    configured_behavior_digest: str
    parameters: tuple[ParameterEvent, ...]


@dataclass(frozen=True)
class ParameterEvent:
    """Typed parameter fact emitted while a Space is instantiated."""

    path: str
    name: str
    kind: ParameterKind
    default_value: Any
    selected_value: Any
    options: list[Any] | None
    minimum: Any | None
    maximum: Any | None
    description: str | None
    metadata: Json | None

    def as_json(self) -> Json:
        return {
            "path": self.path,
            "name": self.name,
            "kind": self.kind,
            "default_value": self.default_value,
            "selected_value": self.selected_value,
            "options": self.options,
            "minimum": self.minimum,
            "maximum": self.maximum,
            "description": self.description,
            "metadata": self.metadata,
        }


class EngineAdapter(Protocol):
    """The one data-shaped contact between sp and an execution engine."""

    def instrument(
        self,
        runtime: Any,
        pins: RunPins,
        tracer_provider: Any,
        *,
        acquire_pins: Callable[[], RunPins] | None = None,
        enrich_openinference: bool = False,
    ) -> Any: ...

    def describe(self, space: SpaceDescriptionRequest) -> IdentityPayload: ...

    def pause_of(self, run_result: Any) -> PauseOutcome | None: ...


def engine_adapter() -> EngineAdapter:
    """Resolve the adapter only when an engine-facing operation is requested."""
    module = import_module("sp.engine")
    return module.HypergraphAdapter()


def flatten_values(values: Json | None, prefix: str = "") -> Json:
    flattened: Json = {}
    for key, value in (values or {}).items():
        path = f"{prefix}.{key}" if prefix else key
        if isinstance(value, dict):
            flattened.update(flatten_values(value, path))
        else:
            flattened[path] = value
    return flattened


def mint_resolution(
    space: Callable[..., Any],
    *,
    runnable: str,
    values: Json | None,
    bindings: tuple[ResolvedContentBinding, ...] = (),
    resources: Mapping[str, Any] | None = None,
) -> tuple[Any, ResolutionDraft]:
    """Instantiate once; return the real value and the record the gate may persist."""
    runtime, draft, _input_signature = describe_resolution(
        space,
        runnable=runnable,
        values=values,
        bindings=bindings,
        resources=resources,
    )
    return runtime, draft


def describe_resolution(
    space: Callable[..., Any],
    *,
    runnable: str,
    values: Json | None,
    bindings: tuple[ResolvedContentBinding, ...] = (),
    resources: Mapping[str, Any] | None = None,
    trial: Json | None = None,
    carried: Mapping[str, ResolutionParameter] | None = None,
    retirable: Collection[str] = (),
) -> tuple[Any, ResolutionDraft, dict[str, str]]:
    """Instantiate once and return runtime, record draft, and caller inputs.

    ``trial`` maps recorded parameter paths to values tried for this one
    Resolution: each wins over ``values`` (a layer's committed value
    included), and the draft marks it, so a trial never reads back as a
    committed setting. ``resources`` reach the instantiation, never the draft.

    ``carried`` holds, by path, each sealed build's parameter whose value is
    stated only because that build recorded it (a release's rebuild): one the
    space no longer reads is dropped, and one the sealed build took by default
    is recorded as defaulted while the code's declared default is unchanged,
    as the sealed build recorded it, so on the code a release was sealed on
    its rebuild is that build exactly. One whose default the code moved is
    recorded as stated: the code would no longer give it.

    ``retirable`` names stated values the space may skip (the settings of a part switched off): one it does not reach
    is left out of the draft. A tried value is never skipped, so one is refused as before.
    """
    trial = dict(trial or {})
    carried = dict(carried or {})
    stated = {**(values or {}), **trial} if trial else values
    # A trial names exact parameter paths, so its values are kept whole.
    submitted = {**flatten_values(values), **trial}
    skippable = frozenset(carried) | (frozenset(retirable) - set(trial) - set(flatten_values(trial)))
    description = engine_adapter().describe(
        SpaceDescriptionRequest(
            definition=space,
            values=stated,
            bindings=bindings,
            resources=checked_resources(space, resources),
            retirable=skippable,
        )
    )
    defaults = {event.path: event.default_value for event in description.parameters}
    submitted = {
        path: value
        for path, value in submitted.items()
        if (path in defaults or path not in skippable)
        and not (path in carried and _still_default(carried[path], defaults[path]))
    }
    chosen: Json = {}
    defaulted: Json = {}
    branches: list[str] = []
    parameters: list[ResolutionParameter] = []
    for event in description.parameters:
        path = event.path
        source = "chosen" if path in submitted else "defaulted"
        selected = event.selected_value
        (chosen if source == "chosen" else defaulted)[path] = selected
        if event.metadata is not None and event.metadata.get("branch"):
            branch = str(event.metadata["branch"])
            if branch not in branches:
                branches.append(branch)
        parameters.append(
            ResolutionParameter(
                path=path,
                kind=event.kind,
                default=event.default_value,
                selected=selected,
                source=source,
                options=event.options,
                metadata=event.metadata,
            )
        )
    draft = ResolutionDraft(
        runnable=runnable,
        code_digest=description.code_digest,
        configured_behavior_digest=description.configured_behavior_digest,
        effective_fingerprint=fingerprint_effective_configuration(
            description.configured_behavior_digest,
            [(parameter.path, parameter.selected) for parameter in parameters],
            [
                (
                    binding.name,
                    None if binding.snapshot is None else binding.snapshot.id,
                )
                for binding in bindings
            ],
        ),
        submitted=submitted,
        chosen=chosen,
        defaulted=defaulted,
        branches=branches,
        parameters=parameters,
        bindings=[
            ResolutionBinding(
                name=binding.name,
                instance_version=(
                    None if binding.snapshot is None else binding.snapshot.id
                ),
                source=binding.source,
            )
            for binding in bindings
        ],
        trial=trial,
    )
    return description.runtime, draft, description.input_signature


def recorded_resolution(record: Manifest | None, runnable: str) -> Resolution:
    """The record a replay was asked for, refused unless it is a Resolution of ``runnable``."""
    if not isinstance(record, Resolution) or record.runnable != runnable:
        raise Conflict(f"manifest is not a resolution for {runnable!r}")
    return record


def replay_resolution(
    space: Callable[..., Any],
    saved: Resolution,
    *,
    resolve: Callable[[str], Manifest],
    resources: Mapping[str, Any] | None = None,
) -> Any:
    """Rebuild one recorded Resolution's runtime exactly, or refuse with what moved.

    Every recorded value is stated, so nothing a layer or the space's defaults
    say today reaches the rebuild. The space's code (and so the runtime it
    builds), its reached parameters and its content bindings must match the record;
    the first that does not is the ``ReplayRefused`` reason. ``resolve``
    reads a record by its Pin, from a Session or a Reading alike.
    """
    bindings = tuple(
        ResolvedContentBinding(
            name=binding.name,
            snapshot=(
                None
                if binding.instance_version is None
                else resolve(binding.instance_version).as_instance_version()
            ),
            source=binding.source,
        )
        for binding in saved.bindings
    )

    def refused(reason: str) -> ReplayRefused:
        return ReplayRefused(
            f"resolution {saved.id} of {saved.runnable!r} no longer replays: "
            f"{reason}; configure a new resolution for this code",
            resolution=saved.id,
        )

    try:
        runtime, replayed, _input_signature = describe_resolution(
            space,
            runnable=saved.runnable,
            values={parameter.path: parameter.selected for parameter in saved.parameters},
            bindings=bindings,
            resources=resources,
        )
    except ValueError as error:
        raise refused(f"the space no longer takes its recorded values ({error})") from error
    # Values first, so a moved value is named as one: the code digest also
    # covers the runtime the space builds, values included. Together the three
    # imply the effective fingerprint.
    if _surface(replayed.parameters) != _surface(saved.parameters):
        raise refused("its parameters' kinds, options or values changed")
    if replayed.bindings != saved.bindings:
        raise refused("its content bindings changed")
    if replayed.code_digest != saved.code_digest:
        raise refused("the space's code changed since it was recorded")
    return runtime


def merge_fold(fold: ScopeFold, values: Json | None) -> Json:
    """Merge caller values under the cascade; a conflicting value refuses.

    The cascade owns its folded fields at a scoped mint and in a release's
    rebuild — silently overriding a caller's contradicting value would be a
    lie in the record.
    """
    merged = dict(values or {})
    for field_path, folded_value in fold.values.items():
        if field_path in merged and merged[field_path] != folded_value:
            raise Conflict(
                f"field {field_path!r} is owned by the cascade at scope "
                f"{fold.scope!r}: folded {folded_value!r}, submitted "
                f"{merged[field_path]!r}"
            )
        merged[field_path] = folded_value
    return merged


def rebuild_release(
    space: Callable[..., Any],
    release: Manifest,
    fold: ScopeFold,
    *,
    runnable: str,
    values: Json | None = None,
    bindings: tuple[ResolvedContentBinding, ...] = (),
    resources: Mapping[str, Any] | None = None,
    built: Resolution | None = None,
    retirable: Collection[str] = (),
) -> tuple[Any, ResolutionDraft, Moved | None]:
    """Build one runnable as a sealed release holds it, and mint nothing.

    ``fold`` is the release's own (``fold_for_release``): the layer versions it
    seals, with the Host's ``values`` filling only fields no sealed layer owns,
    exactly as ``configure(scope=)`` folds the current ones, so the draft is
    the one a build record of that selection holds.

    ``built`` is the build of the runnable the release seals (``sealed_build``),
    when it seals one: every value it recorded that neither the fold nor the
    Host states is stated as recorded, so a default the code moved since the
    seal moves nothing; a setting new to the code takes its default, and a
    default the code no longer reads is dropped. What moved is answered
    (``Moved``, None when the release seals no build). A Host value that
    contradicts the sealed build refuses, as one that contradicts the fold does.

    ``retirable`` is ``describe_resolution``'s: what the seal states for a
    part it switches off is dropped, never refused.

    A value the space refuses refuses the rebuild with ``RebuildRefused``, in
    hypster's words and, for a value the release seals, naming where it was
    sealed: the layer version, or the sealed build that took it as its default.
    """
    stated = merge_fold(fold, values)
    paths = flatten_values(stated)
    recorded = {} if built is None else {parameter.path: parameter for parameter in built.parameters}
    for path, value in paths.items():
        if path in recorded and recorded[path].selected != value:
            raise Conflict(
                f"field {path!r} is owned by the build release {release.id} seals ({built.id if built else ''}): "
                f"recorded {recorded[path].selected!r}, submitted {value!r}"
            )
    kept = {path: parameter for path, parameter in recorded.items() if path not in paths}
    try:
        runtime, draft, _input_signature = describe_resolution(
            space,
            runnable=runnable,
            values={**stated, **{path: parameter.selected for path, parameter in kept.items()}},
            bindings=bindings,
            resources=resources,
            carried=kept,
            retirable=retirable,
        )
    except ValueError as error:
        said = " ".join(str(error).split("\n\n")[0].split())
        sealed = [
            f"{path}={value!r} from {fold.sources[path]}"
            for path, value in fold.values.items()
            if f"'{path}'" in said
        ] + [
            f"{path}={parameter.selected!r} as {'the default' if parameter.source == 'defaulted' else 'a value'} "
            f"its build {built.id} took"
            for path, parameter in kept.items()
            if built is not None and f"'{path}'" in said
        ]
        where = f" (the release seals {', '.join(sealed)})" if sealed else ""
        raise RebuildRefused(
            f"release {release.id} of {runnable!r} no longer builds on this code: "
            f"{said}{where}; seal a new release from a draft this code builds",
            release=release.id,
        ) from error
    return runtime, draft, None if built is None else moved_since(built, draft)


def moved_since(built: Resolution, draft: ResolutionDraft) -> Moved:
    """What moved between a release's sealed build and ``draft``, a build of that release which states every value the
    sealed build recorded that it still reads: each setting the sealed build lacks, each default it took whose
    declared default this code moved (the sealed value kept), and each value it recorded that this code no longer
    reads (dropped). The Gate derives the same from a minted build of the release, and a keyless rebuild from its
    draft."""
    reached = {parameter.path: parameter for parameter in draft.parameters}
    sealed = {parameter.path for parameter in built.parameters}
    return Moved(
        since=built.id,
        new={path: parameter.selected for path, parameter in reached.items() if path not in sealed},
        defaults={
            parameter.path: MovedDefault(sealed=parameter.selected, default=reached[parameter.path].default)
            for parameter in built.parameters
            if parameter.source == "defaulted"
            and parameter.path in reached
            and not _still_default(parameter, reached[parameter.path].default)
        },
        retired={parameter.path: parameter.selected for parameter in built.parameters if parameter.path not in reached},
    )


def _still_default(sealed: ResolutionParameter, default: Any) -> bool:
    """Whether a sealed build's parameter is one it took by default whose declared default this code keeps: the code
    gives it now as it gave it then. A value its code supplies beside the declaration (a nested config's ``values=``)
    is compared by the declaration, as the record keeps it."""
    return sealed.source == "defaulted" and sealed.default == default


def sealed_build(release: Manifest, runnable: str) -> str | None:
    """The build record of ``runnable`` a release seals (``releases.seal(builds=)``); None when it seals none."""
    held = release.state.get("builds") or {}
    return None if runnable not in held else str(held[runnable])


def sealed_content(
    space: Callable[..., Any],
    release: Manifest,
    uses: Mapping[str, str | None] | None,
    *,
    resolve: Callable[[str], Manifest],
) -> tuple[ResolvedContentBinding, ...]:
    """The content a release's rebuild binds: each name in ``uses`` takes the
    release's material it names, so a rebuild reads no version the release
    does not seal (``RebuildRefused`` naming the one it lacks)."""
    sealed = {material.name: material.location for material in release.materials}

    def freeze(binding: str, material: Any) -> InstanceVersion:
        if not isinstance(material, str):
            raise TypeError(
                f"uses[{binding!r}] names one of the release's materials by "
                f"name; got {type(material).__name__}"
            )
        if sealed.get(material) is None:
            raise RebuildRefused(
                f"release {release.id} seals no {material!r} (uses[{binding!r}]); "
                "seal a new release that holds it",
                release=release.id,
            )
        return resolve(str(sealed[material])).as_instance_version()

    return bound_content(content_binding_declarations(space), uses, freeze)


def bound_content(
    declarations: tuple[ContentBindingDeclaration, ...],
    uses: Mapping[str, Any] | None,
    freeze: Callable[[str, Any], InstanceVersion],
) -> tuple[ResolvedContentBinding, ...]:
    """Check ``uses`` against the Space's declared content names and freeze
    each one given to its exact version (``freeze(name, value)``)."""
    supplied = dict(uses or {})
    declared = {declaration.name for declaration in declarations}
    unknown = sorted(set(supplied) - declared)
    if unknown:
        raise TypeError(
            f"unknown uses bindings {unknown!r}; declared bindings are "
            f"{sorted(declared)!r}"
        )
    resolved: list[ResolvedContentBinding] = []
    for declaration in declarations:
        value = supplied.get(declaration.name)
        if value is None:
            if declaration.required:
                raise TypeError(
                    f"required uses binding {declaration.name!r} is missing"
                )
            resolved.append(
                ResolvedContentBinding(
                    name=declaration.name, snapshot=None, source="defaulted"
                )
            )
            continue
        resolved.append(
            ResolvedContentBinding(
                name=declaration.name,
                snapshot=freeze(declaration.name, value),
                source="chosen",
            )
        )
    return tuple(resolved)


def _surface(parameters: list[ResolutionParameter]) -> list[tuple[Any, ...]]:
    return [
        (parameter.path, parameter.kind, parameter.selected, parameter.options, parameter.metadata)
        for parameter in parameters
    ]


def content_binding_declarations(
    space: Callable[..., Any],
) -> tuple[ContentBindingDeclaration, ...]:
    """Read ``uses`` vocabulary: the Space's parameters typed ``InstanceVersion``."""
    return tuple(
        ContentBindingDeclaration(
            name=parameter.name,
            required=parameter.default is Parameter.empty,
        )
        for parameter, is_content in _space_parameters(space)
        if is_content
    )


def takes_host_arguments(space: Callable[..., Any]) -> bool:
    """Whether instantiating ``space`` needs content or a resource the Host must hand it."""
    return any(
        is_content or parameter.default is Parameter.empty
        for parameter, is_content in _space_parameters(space)
    )


def checked_resources(
    space: Callable[..., Any], resources: Mapping[str, Any] | None
) -> dict[str, Any]:
    """The Host's live objects for one instantiation, checked against the Space.

    Every parameter after the Hypster context that is not a content binding is
    a resource: the Host hands it by name and sp never records it. A resource
    is an object (a client, a lane, an opened corpus), never a scalar: a value
    that changes what the runnable does is a setting, declared in the Space
    and recorded.
    """
    given = dict(resources or {})
    declared = {
        parameter.name: parameter
        for parameter, is_content in _space_parameters(space)
        if not is_content
    }
    unknown = sorted(set(given) - set(declared))
    if unknown:
        raise TypeError(
            f"unknown resources {unknown!r}; this space takes the resources "
            f"{sorted(declared)!r} (a parameter typed sp.InstanceVersion is "
            "content, passed in uses=)"
        )
    missing = sorted(
        name
        for name, parameter in declared.items()
        if parameter.default is Parameter.empty and name not in given
    )
    if missing:
        raise TypeError(f"required resources {missing!r} are missing: pass them in resources=")
    for name, value in given.items():
        if value is None or isinstance(value, (bool, int, float, str, bytes)):
            raise TypeError(
                f"resource {name!r} is a {type(value).__name__}, not a live "
                "object: a value that changes what the runnable does is a "
                "setting, declared in the space and recorded"
            )
    return given


def _space_parameters(
    space: Callable[..., Any],
) -> Iterator[tuple[Parameter, bool]]:
    """Each parameter after the Hypster context, and whether it is content."""
    parameters = list(signature(space).parameters.values())
    if not parameters:
        raise TypeError("a Space must declare its Hypster context parameter")
    namespace = _annotation_namespace(space)
    for parameter in parameters[1:]:
        if parameter.kind in (Parameter.POSITIONAL_ONLY, Parameter.VAR_POSITIONAL):
            raise TypeError(
                f"space parameter {parameter.name!r} must be passable by keyword"
            )
        if parameter.kind is Parameter.VAR_KEYWORD:
            raise TypeError("a Space cannot declare open-ended **kwargs")
        is_content = _names_instance_version(parameter.annotation, namespace)
        if is_content and parameter.default not in (Parameter.empty, None):
            raise TypeError(
                f"optional content binding {parameter.name!r} must default to None"
            )
        yield parameter, is_content


def _annotation_namespace(space: Callable[..., Any]) -> dict[str, Any]:
    target: Any = space
    while isinstance(target, partial):
        target = target.func
    target = getattr(target, "__func__", target)
    return dict(getattr(target, "__globals__", {}))


def _names_instance_version(annotation: Any, namespace: dict[str, Any]) -> bool:
    """``InstanceVersion``, alone or with ``None``, as written or postponed."""
    if isinstance(annotation, str):
        try:
            # A postponed annotation is evaluated where it was written, as
            # typing.get_type_hints does; one that names a type imported only
            # for type checking is not content.
            annotation = eval(annotation, namespace)  # noqa: S307
        except Exception:
            return False
    return annotation is InstanceVersion or InstanceVersion in get_args(annotation)


def instantiate_reached_parameters(
    space: Callable[..., Any],
    *,
    values: Json | None = None,
    bindings: tuple[ResolvedContentBinding, ...] = (),
    resources: Mapping[str, Any] | None = None,
) -> list[Json]:
    """Instantiate a space once and return its raw reached-parameter events.

    Used by capability exploration, which needs the full declared vocabulary and
    bounds of every reached parameter without minting an identity. A Space that
    takes content still needs it to be instantiated at all, so ``bindings``
    carries the same resolved snapshots ``configure(uses=)`` freezes — the
    content coordinate is never a missing argument here either — and
    ``resources`` the same live objects the Host hands ``configure``.
    """
    module = import_module("sp.engine")
    return module.instantiate_reached_parameters(
        space,
        values=values,
        bindings=bindings,
        resources=checked_resources(space, resources),
    )
