"""Typed public registry entries and records for Slice 1."""

from __future__ import annotations

from datetime import datetime, timezone
from types import FunctionType
from typing import Any, Generic, Literal, TypeAlias, TypeVar, cast

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from sp.address import InstanceRef, ScopeRef, VersionRef, format_address, parse_address


Json = dict[str, Any]


def _escape_html(value: object) -> str:
    from html import escape

    return escape(str(value), quote=True)


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


class Record(BaseModel):
    model_config = ConfigDict(extra="forbid")

    def __repr__(self) -> str:
        import json

        def render(value: Any, *, depth: int = 0) -> str:
            if isinstance(value, str):
                if len(value) > 72:
                    value = f"{value[:72]}…(+{len(value) - 72} chars)"
                return json.dumps(value, ensure_ascii=False)
            if value is None or isinstance(value, (bool, int, float)):
                return json.dumps(value, ensure_ascii=False)
            if depth >= 2:
                return f"<{type(value).__name__}>"
            if isinstance(value, dict):
                keys = sorted(value, key=str)
                parts = [
                    f"{render(key, depth=depth + 1)}: "
                    f"{render(value[key], depth=depth + 1)}"
                    for key in keys[:4]
                ]
                if len(keys) > 4:
                    parts.append(f"…(+{len(keys) - 4} items)")
                return "{" + ", ".join(parts) + "}"
            if isinstance(value, (list, tuple)):
                parts = [render(item, depth=depth + 1) for item in value[:4]]
                if len(value) > 4:
                    parts.append(f"…(+{len(value) - 4} items)")
                brackets = ("[", "]") if isinstance(value, list) else ("(", ")")
                return brackets[0] + ", ".join(parts) + brackets[1]
            if isinstance(value, Record):
                return repr(value)
            return f"<{type(value).__name__}>"

        fields = list(type(self).model_fields)
        shown = [f"{name}={render(getattr(self, name))}" for name in fields[:4]]
        if len(fields) > 4:
            shown.append(f"…(+{len(fields) - 4} fields)")
        details = " · ".join(shown)
        return f"⟨{type(self).__name__} {details}⟩"

    def _repr_html_(self) -> str:
        role = getattr(self, "role", type(self).__name__)
        role_text = str(role).replace("\n", "\\n").replace("\r", "\\r")
        if len(role_text) > 72:
            role_text = f"{role_text[:72]}…(+{len(role_text) - 72} chars)"
        return (
            '<div class="sp-record" style="border:1px solid #d8dee9;border-radius:8px;'
            'padding:12px 14px;font:13px/1.45 ui-monospace,monospace">'
            '<span style="display:inline-block;padding:2px 7px;border-radius:999px;'
            'background:#eef2ff;color:#3730a3;font-weight:650">'
            f"{_escape_html(role_text)}</span> "
            f"<code>{_escape_html(repr(self))}</code></div>"
        )


class Actor(Record):
    id: str
    name: str
    kind: Literal["human", "agent"]
    role: str
    sponsor: str | None = None
    expires_at: str | None = None
    revoked_at: str | None = None
    aliases: dict[str, str] = Field(default_factory=dict)
    created_at: str

    @property
    def address(self) -> str:
        return self.id


class Grant(Record):
    act: str
    scope_id: str
    effect: Literal["perform", "propose"]
    expires_at: str | None = None
    # Host data that rides with the grant — a quota, a limit, a ticket id.
    # sp stores it, surfaces it back untouched (permissions(), the
    # authorization response context, a minted child's grants) and never
    # interprets it: attenuation and coverage read act/scope/effect/expiry
    # only (ADR 0009).
    attributes: Json = Field(default_factory=dict)

    @field_validator("expires_at")
    @classmethod
    def normalize_expiry(cls, value: str | None) -> str | None:
        if value is None:
            return None
        parsed = datetime.fromisoformat(value)
        if parsed.tzinfo is None:
            raise ValueError("grant expiry must include a timezone")
        return parsed.astimezone(timezone.utc).isoformat()


class HostAct(Record):
    """An act a host declared, which sp grants and checks like its own (a member asks in the host's chat).

    sp never performs it: the host checks it with ``session.may`` before acting. Its declarer holds it at the root,
    so it is handed on by the ordinary doors, a template's ``at(scope)`` included.
    """

    name: str
    reason: str


class Holder(Record):
    """One actor holding rights that reach a scope, with exactly those grants (each names its own scope)."""

    actor: Actor
    grants: list[Grant]


class PermissionTemplate(Record):
    """A named set of rights for people who need the same things (End user, Admin).

    It carries no scope: ``at(scope)`` gives its rights as plain Grants at one
    place, and those Grants are what an actor holds. Nothing records which
    template a grant came from, so `permissions()` lists grants and never a
    saved role name, and taking a template back is taking back its grants.
    """

    name: str
    rights: dict[str, Literal["perform", "propose"]]

    def at(self, scope: str | Scope | ScopeRef) -> list[Grant]:
        scope_id = scope if isinstance(scope, str) else scope.id
        return [
            Grant(act=act, scope_id=scope_id, effect=effect)
            for act, effect in sorted(self.rights.items())
        ]


class Policy(Record):
    """What one act demands at one scope, beyond holding the grant.

    Two demands, both evaluated after the grant check: `human_hand` requires
    the acting credential to be a person; `four_eyes` requires whoever
    resolves a Decision to be someone other than the actor that proposed it.
    The nearest declared policy on the scope chain governs, and `version`
    rises by one on every change so a receipt names the exact policy it was
    judged under.
    """

    act: str
    scope_id: str
    human_hand: bool
    four_eyes: bool
    version: str


class Scope(Record):
    id: str
    display_path: str
    parent_id: str | None = None
    # Soft retirement: the row and its segment stay forever (the display path
    # is never reborn under a fresh id); only default listings drop it.
    retired_at: str | None = None

    @property
    def address(self) -> str:
        return self.id


class Runnable(Record):
    name: str
    space_ref: str
    input_signature: dict[str, str]
    registered_by: str
    registered_by_kind: Literal["human", "agent"]
    scope_id: str = "sp://scope/root"
    under: list[str] = Field(default_factory=list)
    created_at: str

    @property
    def address(self) -> str:
        return format_address("runnable", self.name)


#: The parameter-kind vocabulary, named ONCE by sp and by nobody else.
#:
#: A Space's configuration surface reaches sp as a stream of typed parameter
#: facts, and the kind is what a surface reads to choose a control. sp owns the
#: list so the vocabulary is a wire contract rather than an engine detail
#: leaking into records and TSX: the engine seam refuses a kind that is not
#: here (`sp.engine._RichParameterTracker.record_parameter`), and Studio's form
#: branches on exactly these names. The members are the kinds hypster's
#: parameter tracker actually emits (hypster/hp.py — `int` :589, `float` :647,
#: `text` :703, `bool` :745, `select` :377, `multi_int` :792, `multi_float`
#: :818, `multi_text` :841, `multi_bool` :861, `multi_select` :423, `rules`
#: :937, `schema` :975).
ParameterKind = Literal[
    "int",
    "float",
    "text",
    "bool",
    "select",
    "multi_int",
    "multi_float",
    "multi_text",
    "multi_bool",
    "multi_select",
    "rules",
    "schema",
]


class ResolutionParameter(Record):
    path: str
    kind: ParameterKind
    default: Any
    selected: Any
    source: Literal["chosen", "defaulted"]
    options: list[Any] | None = None
    metadata: Json | None = None


class MovedDefault(Record):
    """A default the code moved since a release was sealed: the value the release's build took (the code's default
    then), which a build of the release keeps, and the code's default now, which it did not take."""

    sealed: Any
    default: Any


class Moved(Record):
    """What moved between a release's sealed build of a runnable and a build of that release on other code (ADR
    0026-a-release-seals-what-its-runnables-were-built-with). Empty when the code reads exactly what the seal holds.

    ``since`` is the sealed build record. ``new`` is each setting the sealed build lacks, with the value this code gave
    it (its default, or the Host's); ``defaults`` each default the release took that this code moved, the sealed value
    kept; ``retired`` each value the sealed build recorded that this code no longer reads and nothing states now, with
    the value dropped. A value a sealed layer sets that the code no longer reads is never retired: it refuses the build.
    """

    since: str
    new: Json = Field(default_factory=dict)
    defaults: dict[str, MovedDefault] = Field(default_factory=dict)
    retired: Json = Field(default_factory=dict)

    def __bool__(self) -> bool:
        return bool(self.new or self.defaults or self.retired)


class ResolutionBinding(Record):
    """One named content coordinate frozen by ``configure(uses=...)``."""

    name: str
    instance_version: str | None
    source: Literal["chosen", "defaulted"]


class ResolutionDraft(Record):
    runnable: str
    code_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    configured_behavior_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    effective_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    submitted: Json
    chosen: Json
    defaulted: Json
    branches: list[str]
    parameters: list[ResolutionParameter]
    bindings: list[ResolutionBinding] = Field(
        default_factory=list, exclude_if=lambda value: not value
    )
    #: Values tried for this one Resolution, by parameter path: each one beat
    #: whatever the cascade or the space would have given it. Absent unless a
    #: trial was asked for, so a plain Resolution keeps its exact bytes.
    trial: Json = Field(default_factory=dict, exclude_if=lambda value: not value)

    @model_validator(mode="after")
    def require_trial_values_chosen(self) -> ResolutionDraft:
        for path, value in self.trial.items():
            if path not in self.chosen or self.chosen[path] != value:
                raise ValueError(
                    f"trial value for {path!r} must be the chosen value it "
                    f"names: tried {value!r}, chosen {self.chosen.get(path)!r}"
                )
        return self

    @model_validator(mode="after")
    def require_unique_binding_names(self) -> ResolutionDraft:
        names = [binding.name for binding in self.bindings]
        if len(names) != len(set(names)):
            raise ValueError("resolution content binding names must be unique")
        return self


class MaterialReference(Record):
    name: str
    digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    location: str | None = None
    media_type: str | None = None


class ProvenanceEdge(Record):
    relation: str
    target: str


class Manifest(Record):
    id: str
    subject: str
    role: str
    state: Json
    materials: list[MaterialReference] = Field(default_factory=list)
    provenance: list[ProvenanceEdge] = Field(default_factory=list)
    principal: str
    scope_id: str = "sp://scope/root"
    under: list[str] = Field(default_factory=list)
    authorization_decision: str | None = None
    policy_version: str | None = None
    created_at: str
    legacy_id: str | None = None
    predecessor_digest: str | None = None

    def canonical_body(self) -> Json:
        return {
            "subject": self.subject,
            "role": self.role,
            "state": self.state,
            "materials": [item.model_dump(mode="json") for item in self.materials],
            "provenance": [item.model_dump(mode="json") for item in self.provenance],
            "principal": self.principal,
            "scope_id": self.scope_id,
            "under": self.under,
            "authorization_decision": self.authorization_decision,
            "policy_version": self.policy_version,
        }

    def canonical_json(self) -> str:
        import json

        return json.dumps(
            self.canonical_body(),
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
        )

    @property
    def body_digest(self) -> str:
        import hashlib

        return hashlib.sha256(self.canonical_json().encode("utf-8")).hexdigest()

    @property
    def address(self) -> str:
        return self.id

    def __repr__(self) -> str:
        import json

        def bounded_text(value: object, limit: int = 72) -> str:
            text = str(value).replace("\n", "\\n").replace("\r", "\\r")
            if len(text) > limit:
                return f"{text[:limit]}…(+{len(text) - limit} chars)"
            return text

        def bounded(value: Any, limit: int = 72) -> str:
            text = json.dumps(
                value,
                sort_keys=True,
                ensure_ascii=False,
                default=lambda item: f"<{type(item).__name__}>",
            )
            if len(text) > limit:
                return f"{text[:limit]}…(+{len(text) - limit} chars)"
            return text

        digest = self.body_digest[:6]
        scope = bounded_text(self.scope_id.rsplit("/", 1)[-1])
        if isinstance(self, Resolution):
            keys = sorted(set(self.chosen) | set(self.defaulted) | set(self.folded))
            parameters = [
                f"{bounded_text(key, 40)}={bounded(self.value(key))} "
                f"({bounded_text(self.provenance_of(key))})"
                for key in keys[:3]
            ]
            if len(keys) > 3:
                parameters.append(f"…(+{len(keys) - 3} parameters)")
            details = " · ".join(parameters)
            suffix = f" · {details}" if details else ""
            runnable = bounded_text(self.runnable.rsplit("/", 1)[-1])
            return f"⟨Resolution {runnable}@{digest} · scope {scope}{suffix}⟩"
        if isinstance(self, InstanceVersion):
            return (
                f"⟨InstanceVersion {bounded_text(self.kind)}/"
                f"{bounded_text(self.instance)}@v{self.version} "
                f"· {digest} · by={bounded(self.by)} · reason={bounded(self.reason)}⟩"
            )
        if isinstance(self, ContentRevision):
            return (
                f"⟨ContentRevision v{self.version} · rev {self.revision} "
                f"· sha256:{self.content_digest[:8]}⟩"
            )
        if isinstance(self, Template):
            return (
                f"⟨Template {bounded_text(self.subject)}@{digest} "
                f"· scopes={len(self.scopes)} "
                f"· instances={len(self.instances)} · layers={len(self.layers)} "
                f"· edges={len(self.edges)}⟩"
            )
        state_keys = sorted(self.state)
        state = [
            f"{bounded_text(key, 40)}={bounded(self.state[key])}"
            for key in state_keys[:3]
        ]
        if len(state_keys) > 3:
            state.append(f"…(+{len(state_keys) - 3} fields)")
        suffix = f" · {' · '.join(state)}" if state else ""
        return (
            f"⟨Manifest {bounded_text(self.role)} {bounded_text(self.subject)}@{digest} "
            f"· scope {scope}{suffix}⟩"
        )

    def _repr_html_(self) -> str:
        import json

        def bounded_text(value: object, limit: int = 160) -> str:
            text = str(value).replace("\n", "\\n").replace("\r", "\\r")
            if len(text) > limit:
                return f"{text[:limit]}…(+{len(text) - limit} chars)"
            return text

        def bounded(value: Any, limit: int = 160) -> str:
            text = json.dumps(
                value,
                sort_keys=True,
                ensure_ascii=False,
                default=lambda item: f"<{type(item).__name__}>",
            )
            if len(text) > limit:
                return f"{text[:limit]}…(+{len(text) - limit} chars)"
            return text

        digest = self.body_digest[:8]
        header = (
            '<div style="display:flex;gap:8px;align-items:center;margin-bottom:8px">'
            '<span style="padding:2px 8px;border-radius:999px;background:#eef2ff;'
            'color:#3730a3;font:650 12px/1.6 ui-sans-serif,sans-serif">'
            f"{_escape_html(bounded_text(self.role))}</span>"
            '<strong style="font:650 14px/1.4 ui-sans-serif,sans-serif">'
            f"{_escape_html(bounded_text(self.subject))}</strong>"
            '<code style="color:#64748b">'
            f"{_escape_html(digest)}</code></div>"
            '<div style="color:#64748b;font:12px/1.4 ui-monospace,monospace;'
            'margin-bottom:10px">'
            f"{_escape_html(bounded_text(self.address))}</div>"
        )
        rows: list[str] = []
        heading = "Details"
        if isinstance(self, Resolution):
            heading = "Effective parameters"
            keys = sorted(set(self.chosen) | set(self.defaulted) | set(self.folded))
            for key in keys[:12]:
                provenance = self.provenance_of(key)
                source_class = (
                    "background:#dcfce7;color:#166534"
                    if provenance == "chosen"
                    else "background:#f1f5f9;color:#475569"
                    if provenance == "defaulted"
                    else "background:#fef3c7;color:#92400e"
                )
                rows.append(
                    "<tr><td>"
                    f"{_escape_html(bounded_text(key))}</td><td><code>"
                    f"{_escape_html(bounded(self.value(key)))}</code></td>"
                    f'<td><span style="{source_class};padding:1px 6px;'
                    'border-radius:999px;white-space:nowrap">'
                    f"{_escape_html(bounded_text(provenance))}</span></td></tr>"
                )
            if len(keys) > 12:
                rows.append(
                    '<tr><td colspan="3" style="color:#64748b">'
                    f"… {_escape_html(len(keys) - 12)} more parameters</td></tr>"
                )
        elif isinstance(self, InstanceVersion):
            details = (
                ("kind", bounded_text(self.kind)),
                ("version", self.version),
                ("actor", bounded_text(self.by)),
                ("reason", bounded(self.reason)),
            )
            rows.extend(
                "<tr><td>"
                f'{_escape_html(label)}</td><td colspan="2"><code>'
                f"{_escape_html(value)}</code></td></tr>"
                for label, value in details
            )
        elif isinstance(self, Template):
            details = (
                ("scopes", len(self.scopes)),
                ("instances", len(self.instances)),
                ("layers", len(self.layers)),
                ("edges", len(self.edges)),
            )
            rows.extend(
                "<tr><td>"
                f'{_escape_html(label)}</td><td colspan="2"><code>'
                f"{_escape_html(value)}</code></td></tr>"
                for label, value in details
            )
        else:
            keys = sorted(self.state)
            rows.extend(
                "<tr><td>"
                f'{_escape_html(bounded_text(key))}</td><td colspan="2"><code>'
                f"{_escape_html(bounded(self.state[key]))}</code></td></tr>"
                for key in keys[:12]
            )
            if len(keys) > 12:
                rows.append(
                    '<tr><td colspan="3" style="color:#64748b">'
                    f"… {_escape_html(len(keys) - 12)} more fields</td></tr>"
                )
        return (
            '<div class="sp-manifest" style="border:1px solid #d8dee9;'
            "border-radius:10px;padding:13px 15px;max-width:760px;"
            'background:#fff;color:#172033">'
            f'{header}<div style="font:650 12px/1.4 ui-sans-serif,sans-serif;'
            f'margin-bottom:5px">{_escape_html(heading)}</div>'
            '<table style="border-collapse:collapse;width:100%;font:12px/1.45 '
            'ui-sans-serif,sans-serif"><tbody>'
            f"{''.join(rows)}</tbody></table></div>"
        )

    @classmethod
    def from_wire(cls, payload: Json) -> Manifest:
        """The role-discriminated parse: storage stays one kind (ADR 0001);
        the CALLER receives the role's typed view. Unknown roles arrive as
        the plain Manifest — never a crash, never a guess."""
        view = _ROLE_VIEWS.get(str(payload.get("role")), Manifest)
        return view.model_validate(payload)

    def as_resolution(self) -> Resolution:
        return _narrow(self, Resolution, "resolution")

    def as_instance_version(self) -> InstanceVersion:
        return _narrow(self, InstanceVersion, "instance-version")

    def as_content_revision(self) -> ContentRevision:
        return _narrow(self, ContentRevision, "content-revision")

    def as_template(self) -> Template:
        return _narrow(self, Template, "scope-template")

    def __getattr__(self, name: str) -> Any:
        # Off-role reads fail LOUDLY, naming the actual role: asking a
        # resolution for `layers` says "this record is a resolution", never
        # a bare KeyError out of the state dict.
        try:
            return super().__getattr__(name)  # type: ignore[misc]
        except AttributeError:
            owners = sorted(
                role for role, fields in _ROLE_FIELDS.items() if name in fields
            )
            if self.role in owners:
                raise AttributeError(
                    f"{name!r} is a {self.role!r} field, but this Manifest "
                    "was built without its role view — parse records with "
                    "Manifest.from_wire to receive the typed view"
                ) from None
            if owners:
                raise AttributeError(
                    f"{name!r} is a {' / '.join(owners)} field; this record "
                    f"is a {self.role!r} manifest ({self.id})"
                ) from None
            raise


class Resolution(Manifest):
    """The config role, typed: one recorded instantiation (CONTEXT.md)."""

    role: Literal["resolution"] = "resolution"

    @property
    def runnable(self) -> str:
        return str(self.state["runnable"])

    @property
    def code_digest(self) -> str:
        return str(self.state["code_digest"])

    @property
    def configured_behavior_digest(self) -> str:
        return str(self.state["configured_behavior_digest"])

    @property
    def effective_fingerprint(self) -> str:
        return str(self.state["effective_fingerprint"])

    @property
    def submitted(self) -> Json:
        return dict(self.state["submitted"])

    @property
    def chosen(self) -> Json:
        return dict(self.state["chosen"])

    @property
    def defaulted(self) -> Json:
        return dict(self.state["defaulted"])

    @property
    def bindings(self) -> list[ResolutionBinding]:
        return [
            ResolutionBinding.model_validate(binding)
            for binding in self.state.get("bindings", [])
        ]

    @property
    def uses(self) -> dict[str, str | None]:
        return {
            binding.name: binding.instance_version for binding in self.bindings
        }

    @property
    def folded(self) -> Json:
        """Per-field cascade provenance a scoped mint recorded:
        ``{field: {"value": …, "layer": "sp://layer/name@vN"}}``; empty for a
        scope-less mint. A field tried over its layer keeps the layer's value
        here; the value that ran is in ``trial``."""
        return {key: dict(entry) for key, entry in self.state.get("folded", {}).items()}

    @property
    def trial(self) -> Json:
        """The values tried for this Resolution alone, by parameter path;
        empty when nothing was tried."""
        return dict(self.state.get("trial", {}))

    @property
    def moved(self) -> Moved | None:
        """For the build of a sealed release (``configure(release=)``) whose release seals its runnable's build: what
        moved between that sealed build and this one, derived by the Gate at the mint. None for any other build, and
        for one where nothing moved."""
        held = self.state.get("moved")
        return None if held is None else Moved.model_validate(held)

    @property
    def branches(self) -> list[str]:
        return list(self.state["branches"])

    @property
    def parameters(self) -> list[ResolutionParameter]:
        return [
            ResolutionParameter.model_validate(item)
            for item in self.state["parameters"]
        ]

    def value(self, key: str) -> Any:
        """One parameter's effective value: chosen → defaulted → folded.

        Membership decides, never truthiness — a chosen ``0``/``False``/``""``
        reads back exactly (the ``.get(k) or`` bug is unrepresentable here).
        """
        chosen = self.state["chosen"]
        if key in chosen:
            return chosen[key]
        defaulted = self.state["defaulted"]
        if key in defaulted:
            return defaulted[key]
        folded = self.state.get("folded", {})
        if key in folded:
            return folded[key]["value"]
        raise KeyError(
            f"{key!r} is not a parameter of this {self.runnable!r} resolution: "
            "not chosen, not defaulted, not folded"
        )

    def provenance_of(self, key: str) -> str:
        """Which register supplied a parameter: ``"trial"``, ``"chosen"``,
        ``"defaulted"``, or ``"folded:sp://layer/name@vN"`` naming the exact
        folded layer."""
        if key in self.state.get("trial", {}):
            return "trial"
        folded = self.state.get("folded", {})
        if key in folded:
            return f"folded:{folded[key]['layer']}"
        if key in self.state["chosen"]:
            return "chosen"
        if key in self.state["defaulted"]:
            return "defaulted"
        raise KeyError(
            f"{key!r} is not a parameter of this {self.runnable!r} resolution: "
            "not chosen, not defaulted, not folded"
        )


class InstanceVersion(Manifest):
    """The content role, typed: one immutable instance state (CONTEXT.md)."""

    role: Literal["instance-version"] = "instance-version"

    @property
    def instance(self) -> str:
        return self.subject

    @property
    def kind(self) -> str:
        return str(self.state["kind"])

    @property
    def version(self) -> int:
        return int(self.state["version"])

    @property
    def reason(self) -> str:
        return str(self.state["reason"])

    @property
    def by(self) -> str:
        return self.principal

    @property
    def by_kind(self) -> str:
        return str(self.state["by_kind"])

    @property
    def authorized_by(self) -> str | None:
        value = self.state["authorized_by"]
        return str(value) if value is not None else None

    @property
    def content_ref(self) -> str:
        value = self.state.get("content_ref")
        if value is not None:
            return str(value)
        content = next(
            (item for item in self.materials if item.name == "content"), None
        )
        if content is None or content.location is None:
            raise AttributeError("instance version has no content reference")
        return content.location

    @property
    def parent(self) -> str | None:
        return next(
            (edge.target for edge in self.provenance if edge.relation == "parent"),
            None,
        )

    @property
    def birth_resolution(self) -> str:
        for edge in self.provenance:
            if edge.relation == "birth-resolution":
                return edge.target
        raise LookupError(
            f"instance version {self.id} carries no birth-resolution edge"
        )

    @property
    def birth_manifest(self) -> str:
        for relation in ("birth-resolution", "birth-version"):
            for edge in self.provenance:
                if edge.relation == relation:
                    return edge.target
        if self.version == 1:
            return self.id
        raise LookupError(f"instance version {self.id} carries no birth provenance")

    @property
    def address(self) -> str:
        return format_address(self.kind, self.instance, f"v{self.version}")

    @property
    def ref(self) -> InstanceRef:
        return InstanceRef(self.kind, self.instance)

    def at(self, version: int) -> VersionRef:
        """A typed ref to this instance at an exact version: ``base.at(1)``."""
        return self.ref.at(version)

    def at_tag(self, tag: str) -> VersionRef:
        """A typed ref to this instance at a named tag: ``base.at_tag("prod")``."""
        return self.ref.at_tag(tag)


class ContentRevision(Manifest):
    """An attested content identity chain; never stored content bytes."""

    role: Literal["content-revision"] = "content-revision"

    @property
    def parent(self) -> str | None:
        value = self.state["parent"]
        return str(value) if value is not None else None

    @property
    def instance_version(self) -> str:
        return str(self.state["instance_version"])

    @property
    def content_digest(self) -> str:
        return str(self.state["content_digest"])

    @property
    def revision(self) -> int:
        return int(self.state["revision"])

    @property
    def version(self) -> int:
        return int(self.state["version"])

    @property
    def reason(self) -> str:
        return str(self.state["reason"])


class ContentRevisionHead(Record):
    """The current attested head for one exact instance-version pin."""

    instance_version: str
    revision: str | None


class ContentRevisionSnapshot(Record):
    """One atomic read of the heads for a run's ordered content pins."""

    heads: list[ContentRevisionHead]


class TemplateScope(Record):
    path: str


class TemplateInstance(Record):
    kind: str
    name: str
    path: str


class TemplateLayer(Record):
    name: str
    path: str
    space: str
    overrides: Json
    source_version: str


class TemplateEdge(Record):
    path: str
    target_kind: str
    target_name: str
    mode: Literal["track", "pin"]
    selector: str


class Template(Manifest):
    """The scope-template role, typed: a materialized scope subtree."""

    role: Literal["scope-template"] = "scope-template"

    @property
    def scope(self) -> str:
        return str(self.state["scope"])

    @property
    def segment(self) -> str:
        return str(self.state["segment"])

    @property
    def scopes(self) -> list[TemplateScope]:
        return [TemplateScope.model_validate(item) for item in self.state["scopes"]]

    @property
    def instances(self) -> list[TemplateInstance]:
        return [
            TemplateInstance.model_validate(item) for item in self.state["instances"]
        ]

    @property
    def layers(self) -> list[TemplateLayer]:
        return [TemplateLayer.model_validate(item) for item in self.state["layers"]]

    @property
    def edges(self) -> list[TemplateEdge]:
        return [TemplateEdge.model_validate(item) for item in self.state["edges"]]


_ROLE_VIEWS: dict[str, type[Manifest]] = {
    "resolution": Resolution,
    "instance-version": InstanceVersion,
    "content-revision": ContentRevision,
    "scope-template": Template,
}


def _view_fields(view: type[Manifest]) -> frozenset[str]:
    return frozenset(
        name
        for name, member in vars(view).items()
        if not name.startswith("_") and isinstance(member, (property, FunctionType))
    )


_ROLE_FIELDS: dict[str, frozenset[str]] = {
    role: _view_fields(view) for role, view in _ROLE_VIEWS.items()
}


ViewT = TypeVar("ViewT", bound=Manifest)


def _narrow(record: Manifest, view: type[ViewT], role: str) -> ViewT:
    if isinstance(record, view):
        return record
    raise TypeError(
        f"this record is a {record.role!r} manifest, not a {role} "
        f"({record.id}); as_…() narrows the role union, it never converts"
    )


class Instance(Record):
    name: str
    kind: str
    birth_manifest: str
    current_manifest: str
    scope_id: str = "sp://scope/root"
    created_at: str
    # Soft retirement: the row and its (kind, name) stay forever (the name is
    # never reborn), only this stamp and the terminal Instance Version move.
    retired_at: str | None = None
    # Second names this instance answers to, in the order they were given.
    # An alias resolves to this exact instance and never shadows a real name;
    # every record — edges included — still stores the canonical ``name``.
    aliases: list[str] = []

    @property
    def birth_resolution(self) -> str:
        return self.birth_manifest

    @property
    def current_version(self) -> str:
        return self.current_manifest

    @property
    def address(self) -> str:
        return format_address(self.kind, self.name)

    @property
    def ref(self) -> InstanceRef:
        return InstanceRef(self.kind, self.name)

    def at(self, version: int) -> VersionRef:
        return self.ref.at(version)

    def at_tag(self, tag: str) -> VersionRef:
        return self.ref.at_tag(tag)


class InstanceSelection(Record):
    instance: Instance
    version: InstanceVersion


class InstanceWritePin(Record):
    kind: str
    name: str
    version: str


class Edge(Record):
    """A cross-layer reference from a scope to a registered instance.

    The mode is chosen per edge: `track` follows a named tag (`selector` is
    the tag), `pin` freezes an exact version (`selector` is the version
    manifest id). Seeding creates no edge at all — only provenance.
    """

    id: str
    scope_id: str
    target_kind: str
    target_name: str
    mode: Literal["track", "pin"]
    selector: str
    created_by: str
    created_at: str

    @property
    def address(self) -> str:
        return self.id

    @property
    def target(self) -> str:
        return format_address(self.target_kind, self.target_name)


class ScopeFold(Record):
    """The cascade folded for one scope and one target space, root to leaf.

    `values` is the per-field fold (deeper overrides win, untouched fields
    absent so the base space default flows); `layers` names the exact layer
    version manifests folded, in fold order — the provenance a mint records.
    """

    scope: str
    space: str
    values: Json
    layers: list[str]
    # Per-field attribution: which folded layer VERSION (by address, in the
    # one grammar) supplied each value — the winner after deeper-overrides.
    sources: dict[str, str] = Field(default_factory=dict)

    @property
    def folded(self) -> Json:
        """Each field with its value and the layer version that supplied it:
        what a scoped mint records as ``Resolution.folded``."""
        return {
            field: {"value": value, "layer": self.sources[field]}
            for field, value in self.values.items()
        }


class ImpactReport(Record):
    """What folds through one scope node's layers.

    `layers` are the layer instance addresses attached at the node;
    `resolutions` are the minted resolutions whose provenance folds through
    any version of those layers; `instances` were born from an affected
    resolution.
    """

    scope: str
    layers: list[str]
    resolutions: list[str]
    instances: list[str]
    count: int


RecordPlane = Literal["manifest", "decision", "instance"]


class RecordFilter(Record):
    """One typed filter over record rows — the binding primitive under widgets.

    Every field is an AND-combined narrowing; an omitted field does not
    constrain. The grammar starts minimal (kind, act, status, scope, time) and
    grows per consumer; no per-screen endpoint substitutes for it.
    """

    record: RecordPlane | None = None
    kind: str | None = None
    role: str | None = None
    act: str | None = None
    status: str | None = None
    scope: str | None = None
    subject: str | None = None
    created_after: str | None = None
    created_before: str | None = None
    actionable_by_viewer: bool = False
    # Retired instances are off by default on the instance plane; every other
    # plane ignores this field (a retired thing's records stay queryable).
    include_retired: bool = False


class RecordRow(Record):
    """One record projected into the shared row shape a filter selects over."""

    record: RecordPlane
    id: str
    subject: str
    scope_id: str
    created_at: str
    kind: str | None = None
    role: str | None = None
    act: str | None = None
    status: str | None = None
    # The full record, when the query asked for hydration — the seam every
    # list verb rides so filtered lists ARE query(RecordFilter).
    payload: Json | None = None


class QueryResult(Record):
    count: int
    records: list[RecordRow]
    # Stable keyset cursor over (created_at, id); None when the walk is done.
    next_cursor: str | None = None


class KindColumn(Record):
    name: str
    label: str
    type: str = "text"


class DecisionOptionSchema(Record):
    name: str
    label: str
    effect: str | None = None


class DecisionSchema(Record):
    """One decision shape a kind can raise; identical whether hand- or graph-authored."""

    act: str
    options: list[DecisionOptionSchema] = Field(default_factory=list)
    source: Literal["authored", "graph"] = "authored"


class KindManifest(Record):
    """A registered declaration of an instance kind's shape — declarations only.

    Doors are discovery-only pointers to registered Runnables. Behavior in a
    manifest is refused at registration — a manifest declares shape, never
    executes it. A creation_operation is the same discovery-only pointer for
    birth: the Host runs it as an ordinary runnable, born-first (ADR 0013).
    """

    kind: str
    family: Literal["config-backed", "state-backed", "document-payload"]
    # Display words (two-register law: the kind name is the record noun; the
    # label is what the UI says aloud). None → derived from the kind name.
    label: str | None = None
    label_singular: str | None = None
    # Navigation shelf: "primary" kinds sit in the main nav; "parked" kinds
    # stay reachable but out of the primary surface.
    nav: Literal["primary", "parked"] = "primary"
    columns: list[KindColumn] = Field(default_factory=list)
    lifecycle: list[str] = Field(default_factory=list)
    # Plain-register one-liners keyed by lifecycle stage — a shown state word
    # without a meaning is jargon.
    lifecycle_meanings: dict[str, str] = Field(default_factory=dict)
    actions: list[str] = Field(default_factory=list)
    decision_schemas: list[DecisionSchema] = Field(default_factory=list)
    outcome_vocabulary: list[str] = Field(default_factory=list)
    doors: dict[str, str] = Field(default_factory=dict)
    meta: dict[str, Literal["str"]] = Field(default_factory=dict)
    creation_operation: str | None = None
    # UI-vocabulary glyph hint; the UI maps hint→glyph generically and must
    # never select behavior by kind name.
    icon: str | None = None


class DoorPointer(Record):
    """One discovery-only pointer from a kind door to a registered Runnable."""

    runnable: str
    address: str


def reject_manifest_behavior(declaration: Any, *, path: str = "") -> None:
    """Refuse any callable smuggled into a declaration, naming the field.

    Kind manifests carry static declarations. Rendering logic or any other
    behavior in a manifest is the failure mode that would quietly rebuild
    bespoke UI inside records, so it is refused at registration.
    """
    if callable(declaration):
        field = path or "<root>"
        raise ValueError(
            f"kind manifest field {field} carries behavior; "
            "a manifest declares shape, never executes it"
        )
    if isinstance(declaration, dict):
        for key, value in declaration.items():
            child = f"{path}.{key}" if path else str(key)
            reject_manifest_behavior(value, path=child)
    elif isinstance(declaration, (list, tuple)):
        for index, value in enumerate(declaration):
            reject_manifest_behavior(value, path=f"{path}[{index}]")


class ExploredParameter(Record):
    """One reached parameter with its full declared vocabulary and reachable subset.

    `options` is the full-space vocabulary the space declares; `reachable` is the
    subset a specific instance's live bindings can reach, or None when the
    parameter is not gated by instance state. Absent options render disabled,
    never missing.
    """

    path: str
    kind: ParameterKind
    default: Any
    options: list[Any] | None = None
    reachable: list[Any] | None = None
    minimum: Any = None
    maximum: Any = None
    metadata: Json | None = None


class Exploration(Record):
    runnable: str
    instance: str
    version: str
    parameters: list[ExploredParameter]


class PendingOption(Record):
    """One applicable option on a pending decision, with its declared effect."""

    name: str
    label: str
    effect: str | None = None


class PendingWorkItem(Record):
    """A pending decision projected for review — the wire shape widgets read.

    `kind` is the act raising the work, `ref` is the decision to apply,
    `sentence` reads the proposal in words, `options` carry the declared effect
    of each choice, and `record` is the proposal payload — an unknown shape is
    surfaced raw, never dropped.
    """

    kind: str
    ref: str
    subject: str
    # The subject's registered instance kind (None when the subject is not an
    # instance) — lets a card's subject chip navigate to the instance home.
    subject_kind: str | None = None
    sentence: str
    options: list[PendingOption]
    record: Json
    binding_status: Literal["exact", "unbound", "observation"]
    # Provenance on the card face: who raised this, and when.
    proposed_by: str
    proposed_at: str


class Decision(Record):
    id: str
    act: str
    subject: str
    proposal: Json | KnownProposal = Field(union_mode="left_to_right")
    status: Literal["pending", "resolved"]
    proposed_by: str
    proposed_by_kind: Literal["human", "agent"]
    scope_id: str = "sp://scope/root"
    proposed_under: list[str] = Field(default_factory=list)
    reason: str
    from_manifest: str | None = None
    to_manifest: str | None = None
    option_targets: dict[str, str] = Field(default_factory=dict)
    binding_status: Literal["exact", "unbound", "observation"] = "observation"
    proposal_authorization_decision: str | None = None
    proposal_policy_version: str | None = None
    resolution: Json | None = None
    resolved_by: str | None = None
    resolved_by_kind: Literal["human", "agent"] | None = None
    resolved_under: list[str] = Field(default_factory=list)
    resolved_reason: str | None = None
    application: Json | KnownApplication | None = Field(
        default=None, union_mode="left_to_right"
    )
    resolution_authorization_decision: str | None = None
    resolution_policy_version: str | None = None
    created_at: str
    resolved_at: str | None = None

    @model_validator(mode="before")
    @classmethod
    def type_known_payloads(cls, value: Any) -> Any:
        """Parse known proposal/application payloads; preserve future acts raw."""
        if not isinstance(value, dict):
            return value
        act = value.get("act")
        proposal = value.get("proposal")
        if not isinstance(act, str) or not isinstance(proposal, dict):
            return value
        typed = _known_proposal(act, proposal)
        application = value.get("application")
        typed_application = (
            _known_application(act, application)
            if isinstance(application, dict)
            else None
        )
        if typed is None and typed_application is None:
            return value
        parsed = dict(value)
        if typed is not None:
            parsed["proposal"] = typed
        if typed_application is not None:
            parsed["application"] = typed_application
        return parsed

    @property
    def address(self) -> str:
        return self.id

    def __repr__(self) -> str:
        import json

        def bounded_text(value: object, limit: int = 80) -> str:
            text = str(value).replace("\n", "\\n").replace("\r", "\\r")
            if len(text) > limit:
                return f"{text[:limit]}…(+{len(text) - limit} chars)"
            return text

        reason = json.dumps(self.reason, ensure_ascii=False)
        if len(reason) > 80:
            reason = f"{reason[:80]}…(+{len(reason) - 80} chars)"
        digest = self.id.rsplit("/", 1)[-1][:8]
        return (
            f"⟨Decision {self.status} {bounded_text(self.act)}@{bounded_text(digest)} "
            f"· subject={bounded_text(self.subject)} "
            f"· reason={reason}⟩"
        )

    def _repr_html_(self) -> str:
        import json

        def bounded_text(value: object, limit: int = 240) -> str:
            text = str(value).replace("\n", "\\n").replace("\r", "\\r")
            if len(text) > limit:
                return f"{text[:limit]}…(+{len(text) - limit} chars)"
            return text

        def bounded(value: Any, limit: int = 240) -> str:
            text = json.dumps(
                value,
                sort_keys=True,
                ensure_ascii=False,
                default=lambda item: f"<{type(item).__name__}>",
            )
            if len(text) > limit:
                return f"{text[:limit]}…(+{len(text) - limit} chars)"
            return text

        digest = self.id.rsplit("/", 1)[-1][:8]
        details = (
            ("subject", bounded_text(self.subject)),
            ("proposed by", bounded_text(self.proposed_by)),
            ("reason", bounded(self.reason)),
            ("proposal", bounded(self.proposal)),
        )
        detail_rows = "".join(
            "<tr><td>"
            f"{_escape_html(label)}</td><td><code>"
            f"{_escape_html(value)}</code></td></tr>"
            for label, value in details
        )
        options = sorted(self.option_targets.items())
        option_rows = "".join(
            "<tr><td>"
            f"{_escape_html(bounded_text(label))}</td><td><code>"
            f"{_escape_html(bounded_text(self.act))}</code></td><td><code>"
            f"{_escape_html(bounded_text(target))}</code></td></tr>"
            for label, target in options[:12]
        )
        if len(options) > 12:
            option_rows += (
                '<tr><td colspan="3" style="color:#64748b">'
                f"… {_escape_html(len(options) - 12)} more options</td></tr>"
            )
        if not option_rows and self.to_manifest is not None:
            # T17 will thread typed proposal option labels through Decision.
            # Until then, show the real single transition without inventing its label.
            option_rows = (
                "<tr><td>1 option</td><td><code>decide applies "
                f"{_escape_html(bounded_text(self.act))}</code></td><td><code>"
                f"{_escape_html(bounded_text(self.to_manifest))}</code></td></tr>"
            )
        elif not option_rows:
            option_rows = (
                '<tr><td colspan="3" style="color:#64748b">'
                "Option details are not carried by this Decision</td></tr>"
            )
        return (
            '<div class="sp-decision" style="border:1px solid #d8dee9;'
            "border-radius:10px;padding:13px 15px;max-width:760px;"
            'background:#fff;color:#172033">'
            '<div style="display:flex;gap:8px;align-items:center;margin-bottom:8px">'
            '<span style="padding:2px 8px;border-radius:999px;background:#fef3c7;'
            'color:#92400e;font:650 12px/1.6 ui-sans-serif,sans-serif">'
            f"{_escape_html(bounded_text(self.status))}</span>"
            '<strong style="font:650 14px/1.4 ui-sans-serif,sans-serif">'
            f"{_escape_html(bounded_text(self.act))}</strong>"
            '<code style="color:#64748b">'
            f"{_escape_html(bounded_text(digest))}</code></div>"
            '<div style="color:#64748b;font:12px/1.4 ui-monospace,monospace;'
            'margin-bottom:10px">'
            f"{_escape_html(bounded_text(self.address))}</div>"
            '<table style="border-collapse:collapse;width:100%;font:12px/1.45 '
            'ui-sans-serif,sans-serif"><tbody>'
            f"{detail_rows}</tbody></table>"
            '<div style="font:650 12px/1.4 ui-sans-serif,sans-serif;'
            'margin:10px 0 5px">Options</div>'
            '<table style="border-collapse:collapse;width:100%;font:12px/1.45 '
            'ui-sans-serif,sans-serif"><thead><tr><th align="left">Option</th>'
            '<th align="left">Act</th><th align="left">Target</th></tr></thead><tbody>'
            f"{option_rows}</tbody></table></div>"
        )


PayloadT = TypeVar("PayloadT")


class KnownPending(Record, Generic[PayloadT]):
    """One pending decision whose act sp knows — its proposal arrives typed.

    ``decision`` is the id ``decide()`` takes; ``payload`` is the act's typed
    proposal model. Acts outside the registry (or a known act whose payload
    no longer parses) arrive as :class:`UnknownPending` — never a crash.
    """

    act: str
    decision: str
    subject: str
    sentence: str
    options: list[PendingOption]
    binding_status: Literal["exact", "unbound", "observation"]
    payload: PayloadT


class UnknownPending(Record):
    """One pending decision whose act sp does not know: raw payload intact."""

    act: str
    decision: str
    subject: str
    sentence: str
    options: list[PendingOption]
    binding_status: Literal["exact", "unbound", "observation"]
    raw: Json


class InstanceCreationProposal(Record):
    """The instances.create proposal: one exact birth parked for approval."""

    name: str
    kind: str
    resolution: ResolutionDraft | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    content_ref: str | None = Field(
        default=None,
        pattern=r"^sha256:[0-9a-f]{64}$",
        exclude_if=lambda value: value is None,
    )
    target_manifest: str

    @model_validator(mode="after")
    def require_one_birth_shape(self) -> InstanceCreationProposal:
        if (self.resolution is None) == (self.content_ref is None):
            raise ValueError(
                "instance creation proposal requires exactly one of resolution "
                "or content_ref"
            )
        return self


class InstancePublicationProposal(Record):
    """The instances.publish proposal: one exact next version for approval."""

    kind: str
    instance: str
    content_ref: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    from_version: str
    target_manifest: str


class ResidenceTransferItem(Record):
    """One exact source Instance Version and its canonical JSON content."""

    source_pin: str
    manifest: InstanceVersion
    content: Json


class ResidenceTransfer(Record):
    """Caller-mediated transport between physically independent Residences."""

    format_version: Literal[1] = 1
    source_residence: str = Field(pattern=r"^sp://residence/[0-9a-f]{32}$")
    items: list[ResidenceTransferItem]
    digest: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")

    def unsigned_payload(self) -> Json:
        return self.model_dump(mode="json", exclude={"digest"})

    def computed_digest(self) -> str:
        import hashlib
        import json

        encoded = json.dumps(
            self.unsigned_payload(),
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
        )
        return f"sha256:{hashlib.sha256(encoded.encode('utf-8')).hexdigest()}"


class ResidenceTransferImport(Record):
    source_pin: str
    destination_pin: str
    outcome: Literal["born", "published", "existing"]


class ResidenceTransferReceipt(Record):
    transfer_digest: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    destination_residence: str = Field(pattern=r"^sp://residence/[0-9a-f]{32}$")
    items: list[ResidenceTransferImport]


class ScopeTransferScope(Record):
    """One scope of a moving subtree, by its path under the subtree's top (``""`` is the top itself)."""

    id: str
    path: str
    retired_at: str | None = None


class ScopeTransferActor(Record):
    """One person or agent who comes with a scope, as the world they left holds them: each key only its hash, and
    none for that world's root operator, who signs in nowhere else."""

    id: str
    name: str
    kind: Literal["human", "agent"]
    created_at: str
    expires_at: str | None = None
    revoked_at: str | None = None
    key_hashes: list[str] = Field(default_factory=list)


class ScopeTransferGrant(Record):
    """One right held in the moving subtree, at the scope its ``path`` names under the top."""

    actor: str
    act: str
    path: str
    effect: Literal["perform", "propose"]
    expires_at: str | None = None
    attributes: Json = Field(default_factory=dict)


class ScopeTransfer(Record):
    """A scope's people, their rights in it and the decisions made in it, as another world takes them in under one
    of its scopes (ADR 0027). Each decision is its row as recorded, its scope named
    by ``path``; a decision about a record (one that names a manifest) moves with that record, never here."""

    format_version: Literal[1] = 1
    source_residence: str = Field(pattern=r"^sp://residence/[0-9a-f]{32}$")
    scope: str
    scopes: list[ScopeTransferScope]
    actors: list[ScopeTransferActor]
    grants: list[ScopeTransferGrant]
    decisions: list[Json]
    digest: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")

    def unsigned_payload(self) -> Json:
        return self.model_dump(mode="json", exclude={"digest"})

    def computed_digest(self) -> str:
        import hashlib
        import json

        encoded = json.dumps(self.unsigned_payload(), sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        return f"sha256:{hashlib.sha256(encoded.encode('utf-8')).hexdigest()}"


class ScopeTransferReceipt(Record):
    """What a scope's move-in wrote: each person it brought, by the name they have here, and how many scopes, rights
    and decisions were new. Taking the same transfer in again writes nothing and answers none."""

    transfer_digest: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    destination_residence: str = Field(pattern=r"^sp://residence/[0-9a-f]{32}$")
    under: str
    actors: dict[str, str]
    scopes: int
    grants: int
    decisions: int


class PromotionStep(Record):
    """One side of a promotion: the layer instance and its version move."""

    instance: str
    from_version: str
    to_version: str


class PromotionProposal(Record):
    """The layers.promote proposal: move one override one layer up."""

    kind: str
    space: str
    field: str
    value: Any
    lower: PromotionStep
    upper: PromotionStep
    options: list[str]


class UpgradeProposal(Record):
    """The edges.upgrade proposal an upstream release parks at a pin."""

    kind: str
    instance: str
    edge: str
    pinning_scope: str
    from_version: str
    to_version: str
    diff: Json
    options: list[str]


class SetLiveProposal(Record):
    """The deployments.set-live proposal: fold one release into a name.

    ``proposed_release=None`` IS the proposal to take the deployment off:
    absence is a set-live target, never a retire verb (ADR 0002, ADR 0014).
    """

    current_release: str | None
    proposed_release: str | None
    evidence: list[str]


class GoldenAdmissionProposal(Record):
    """The test-sets.admit-golden proposal: one curated case for the set."""

    instance: str
    golden: Json
    options: list[str]
    current_instance_version: str
    proposed_content_digest: str


class GoldenRetirementProposal(Record):
    """The test-sets.retire-golden proposal: remove one curated case."""

    instance: str
    golden_id: str


class PreparedIndexProposal(Record):
    """One prepared index bound to an upload decision option."""

    prepared_id: str
    storage_ref: str
    vector_count: int
    dimensions: int


class UploadRunProposal(Record):
    """The exact run that derived an upload's candidate content."""

    trace_id: str
    resolution: str


class UploadProposal(Record):
    """The instances.upload proposal: choose how a document collision lands."""

    instance: str
    upload: str
    existing_document: str
    current_instance_version: str
    options: list[str]
    option_targets: dict[str, str]
    option_indexes: dict[str, PreparedIndexProposal]
    run: UploadRunProposal


class TableQuestion(Record):
    """One engine-owned waiting-row question presented to the Gate as data."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    about: str
    ask: Any
    answer_name: str
    provenance: str

    @model_validator(mode="after")
    def require_structural_ask(self) -> TableQuestion:
        prompt = getattr(self.ask, "prompt", None)
        if not isinstance(prompt, str):
            raise ValueError("TableQuestion.ask.prompt must be a string")
        options = getattr(self.ask, "options", None)
        if options is not None and (
            not isinstance(options, tuple)
            or not all(isinstance(option, str) for option in options)
        ):
            raise ValueError(
                "TableQuestion.ask.options must be a tuple of strings or None"
            )
        if not hasattr(self.ask, "answer_type"):
            raise ValueError("TableQuestion.ask must expose answer_type")
        evidence = getattr(self.ask, "evidence", None)
        if not isinstance(evidence, tuple):
            raise ValueError("TableQuestion.ask.evidence must be a tuple")
        return self


class QuestionProposal(Record):
    """The engine-owned question fact recorded when its answer is decided."""

    about: str
    prompt: str
    options: list[str] | None
    answer_name: str
    provenance: str


class InterruptSource(Record):
    """The recorded run facts that raised an execution-agnostic interrupt."""

    resolution: str | None = None
    trace: str | None = None
    node: str | None = None


class InterruptResume(Record):
    """A registry-first recipe an external executor can re-drive verbatim."""

    target: str
    values: Json
    inputs: Json
    seeds: Json
    response_key: str

    @field_validator("target")
    @classmethod
    def require_runnable_target(cls, value: str) -> str:
        target = parse_address(value)
        if target.kind != "runnable" or target.selector is not None:
            raise ValueError("interrupt resume target must name a runnable")
        return value


class InterruptProposal(Record):
    """One caller-parked question plus the recipe an executor may later read.

    With no ``resume``, the question is about the host's own act (approve an
    item, add a row): the host performs it once the decision says so, and no
    executor re-drives anything.
    """

    kind: str
    prompt: str
    options: list[str]
    payload: Json
    response_key: str
    source: InterruptSource = Field(default_factory=InterruptSource)
    resume: Json | None = None

    @field_validator("resume")
    @classmethod
    def require_registry_first_resume(cls, value: Json | None) -> Json | None:
        if value is not None:
            InterruptResume.model_validate(value)
        return value


class TransitionReceipt(Record):
    """The exact manifest movement recorded when a transition applies.

    ``to_manifest=None`` is the movement TO absence — only a deployment
    writes one, when a set-live decision takes the name off.
    """

    from_manifest: str | None
    to_manifest: str | None
    applied_by: str


class UploadReceipt(TransitionReceipt):
    """The upload and instance version recorded when an upload applies."""

    instance_version: str
    upload: str


class RecallReceipt(Record):
    """The manifest permanently condemned by an applied recall."""

    recalled_manifest: str


class InterruptReceipt(Record):
    """The chosen interrupt option and its optional structured response."""

    option: str
    answer: Json | None = None


class QuestionReceipt(Record):
    """The pulled-question answer a Host applies to its own row."""

    option: str
    answer: Json | None = None


KnownProposal: TypeAlias = (
    InstanceCreationProposal
    | InstancePublicationProposal
    | PromotionProposal
    | UpgradeProposal
    | SetLiveProposal
    | GoldenAdmissionProposal
    | GoldenRetirementProposal
    | UploadProposal
    | QuestionProposal
    | InterruptProposal
)

KnownApplication: TypeAlias = (
    TransitionReceipt
    | UploadReceipt
    | RecallReceipt
    | InterruptReceipt
    | QuestionReceipt
)


# The acts whose proposals sp itself writes, so their shape is contract.
# Anything else projects as UnknownPending(raw=…) — raw payload intact.
PENDING_PAYLOADS: dict[str, type[Record]] = {
    "instances.create": InstanceCreationProposal,
    "instances.publish": InstancePublicationProposal,
    "layers.promote": PromotionProposal,
    "edges.upgrade": UpgradeProposal,
    "deployments.set-live": SetLiveProposal,
    "test-sets.admit-golden": GoldenAdmissionProposal,
    "test-sets.retire-golden": GoldenRetirementProposal,
    "instances.upload": UploadProposal,
    "questions.decide": QuestionProposal,
    "runs.interrupt": InterruptProposal,
}

# Parked decisions share the exact-manifest transition receipt except uploads,
# which additionally bind the project upload. Resolved-at-birth ledger acts are
# included because Decision.application is typed for every application writer.
APPLICATION_PAYLOADS: dict[str, type[Record]] = {
    act: TransitionReceipt for act in PENDING_PAYLOADS
}
APPLICATION_PAYLOADS.update(
    {
        "instances.upload": UploadReceipt,
        "tags.move": TransitionReceipt,
        "manifests.recall": RecallReceipt,
        "questions.decide": QuestionReceipt,
        "runs.interrupt": InterruptReceipt,
    }
)


def _known_proposal(act: str, raw: Json) -> KnownProposal | None:
    model = PENDING_PAYLOADS.get(act)
    if model is None:
        return None
    try:
        return cast(KnownProposal, model.model_validate(raw))
    except ValueError:
        return None


def _known_application(act: str, raw: Json) -> KnownApplication | None:
    model = APPLICATION_PAYLOADS.get(act)
    if model is None:
        return None
    try:
        return cast(KnownApplication, model.model_validate(raw))
    except ValueError:
        return None


# Decision is declared before the proposal registry so its ledger fields stay
# together. Resolve the forward proposal alias once the complete registry exists.
Decision.model_rebuild()


def pending_view(
    item: PendingWorkItem,
) -> KnownPending[KnownProposal] | UnknownPending:
    """Project one wire pending-work row into the typed pending union."""
    payload = _known_proposal(item.kind, item.record)
    if payload is not None:
        return KnownPending[KnownProposal](
            act=item.kind,
            decision=item.ref,
            subject=item.subject,
            sentence=item.sentence,
            options=item.options,
            binding_status=item.binding_status,
            payload=payload,
        )
    return UnknownPending(
        act=item.kind,
        decision=item.ref,
        subject=item.subject,
        sentence=item.sentence,
        options=item.options,
        binding_status=item.binding_status,
        raw=item.record,
    )


class LiveDeployment(Record):
    """Ephemeral fold of one deployment's applied decisions.

    ``release=None`` means the deployment is OFF — a decision took it off,
    and ``decision`` names that decision. A name that never went live has
    no fold at all and is not found. ``scope_id`` is where the deployment
    lives: every proposal and decision for it is checked there.
    """

    name: str
    release: Manifest | None
    decision: str
    scope_id: str


class AgentRun(Record):
    trace_id: str
    resolution: str
    content: list[str]
    composed_from: list[str]
    answer: str


class TraceSpan(Record):
    id: str
    name: str
    parent_id: str | None = None
    attributes: dict[str, Any]


class Trace(Record):
    trace_id: str
    spans: list[TraceSpan]


class Verdict(Record):
    id: str
    trace_id: str
    span_id: str
    correct: bool
    unsafe_omission: bool
    note: str
    source: Literal["human", "machine"]
    actor: str | None
    external_user_id: str | None
    population: Literal["curated", "production"]


class AnswerTrace(Record):
    trace_id: str
    question: str
    answer: str
    resolution: str
    content: list[str]


class Golden(Record):
    id: str
    source_trace_id: str
    question: str
    observed_answer: str
    expected_answer: str
    answer_resolution: str
    answer_content: list[str]
    proposing_actor: str
    admission_decision: str
    origin: GoldenOrigin

    @property
    def readiness(self) -> CaseReadiness:
        has_question = bool(self.question.strip())
        has_expected = bool(self.expected_answer.strip())
        return CaseReadiness(
            has_question=has_question,
            has_expected_answer=has_expected,
            ready=has_question and has_expected,
        )


class GoldenOrigin(Record):
    kind: Literal["manual", "chat", "run", "agent"]
    run: str | None = None

    @model_validator(mode="after")
    def require_run_for_run_origin(self) -> GoldenOrigin:
        if self.kind == "run" and self.run is None:
            raise ValueError("run origin requires run")
        if self.kind != "run" and self.run is not None:
            raise ValueError("only run origin may name a run")
        return self


class CaseReadiness(Record):
    has_question: bool
    has_expected_answer: bool
    ready: bool


class MetricCell(Record):
    metric: str
    passed: bool
    explanation: str


class TestSetVersion(Record):
    version: Manifest
    goldens: list[Golden]


class JudgeVerdict(Record):
    passed: bool
    explanation: str


class EvaluationCase(Record):
    golden_id: str
    question: str
    expected_answer: str
    actual_answer: str
    metrics: list[MetricCell]
    answer_trace_id: str
    target_resolution: str
    answer_content: list[str]
    population: Literal["curated", "production"]


class EvaluationAggregate(Record):
    metric: str
    passed: int
    total: int
    pass_rate: float
    case_ids: list[str]


class Evaluation(Record):
    trace_id: str
    target_resolution: str
    test_set_version: str
    judge_resolution: str
    metrics: list[str]
    cases: list[EvaluationCase]
    aggregates: list[EvaluationAggregate]

    @model_validator(mode="after")
    def require_exact_metric_vectors(self) -> Evaluation:
        if not self.metrics or len(set(self.metrics)) != len(self.metrics):
            raise ValueError("evaluation metrics must be a non-empty unique list")
        declared = set(self.metrics)
        for case in self.cases:
            cells = [cell.metric for cell in case.metrics]
            if len(cells) != len(set(cells)) or set(cells) != declared:
                raise ValueError(
                    f"case {case.golden_id!r} must carry exactly one cell per declared metric"
                )
        aggregate_metrics = [item.metric for item in self.aggregates]
        if aggregate_metrics != self.metrics:
            raise ValueError("evaluation aggregates must match declared metric order")
        return self


class ReachedParameter(Record):
    path: str
    selected: Any


class EffectiveConfigurationKey(Record):
    effective_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    reached: tuple[ReachedParameter, ...]


class EvaluationGroup(Record):
    effective_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    resolution_ids: list[str]
    trace_ids: list[str]


class ParameterChange(Record):
    path: str
    before: Any
    after: Any


class CaseMovement(Record):
    golden_id: str
    before: bool
    after: bool
    movement: Literal["improved", "regressed", "unchanged"]
    metric: str


class EvaluationComparison(Record):
    baseline_trace_id: str
    candidate_trace_id: str
    changed_parameter: ParameterChange
    cases: list[CaseMovement]
    configuration_groups: list[EvaluationGroup]


class CompatVerdict(Record):
    key: str
    status: Literal["applies", "issue"]
    reason: str | None = None
    hint: str | None = None


class CompatReport(Record):
    savedFp: str
    currentFp: str
    verdicts: list[CompatVerdict]


class ChainVerification(Record):
    valid: bool
    first_break: str | None = None


ResolvedRecord = Manifest
