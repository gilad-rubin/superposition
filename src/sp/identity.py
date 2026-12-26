"""Substrate-neutral exact identity for configured runtime values."""

from __future__ import annotations

import ast
import base64
import functools
import hashlib
import inspect
import json
import marshal
import math
import os
import re
import weakref
from collections.abc import Mapping
from dataclasses import dataclass, field, fields, is_dataclass
from enum import Enum
from types import CodeType, FunctionType, MethodType
from typing import Any, Callable

from pydantic import BaseModel


KNOWN_BUILTIN_TYPES = {
    str: "str",
    int: "int",
    bool: "bool",
    list: "list",
    dict: "dict",
    tuple: "tuple",
}


class IdentityUnavailableError(ValueError):
    """An exact, deterministic identity cannot be derived for a value."""


@dataclass(frozen=True)
class RuntimeIdentity:
    """The exact record digest and reached configured-behavior digest."""

    code_digest: str
    configured_behavior_digest: str


_UNHANDLED = object()
_EnginePayload = Callable[..., Any]


@dataclass(frozen=True)
class _PayloadContext:
    engine_payload: _EnginePayload
    #: The Host's live objects by ``id()``, each with the name it was handed
    #: under: identity names a resource and never reads it.
    resources: Mapping[int, str] = field(default_factory=dict)

    def value(self, value: Any, *, seen: set[int]) -> Any:
        return _value_payload(value, seen=seen, context=self)


def _resource_names(resources: Mapping[str, Any]) -> dict[int, str]:
    """Each resource, and each object a resource holds in a container, by id.

    A config may keep one lane out of a mapping of lanes; that lane is the
    Host's as much as the mapping is. Scalars inside a container are values.
    """
    names: dict[int, str] = {}

    def mark(value: Any, name: str) -> None:
        if value is None or type(value) in (bool, int, float, str, bytes):
            return
        if id(value) in names:
            return
        names[id(value)] = name
        if isinstance(value, Mapping):
            for key, item in value.items():
                mark(item, f"{name}.{key}")
        elif isinstance(value, (list, tuple)):
            for index, item in enumerate(value):
                mark(item, f"{name}[{index}]")

    for name, value in resources.items():
        mark(value, name)
    return names


def canonical_sha256(value: Any) -> str:
    """Hash an already deterministic JSON-safe identity payload."""
    encoded = json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    )
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


class _FormattedStrings(ast.NodeTransformer):
    """Each f-string as a call no source can hold: patches of Python 3.12 differ in the quotes ``ast.unparse`` writes
    inside one, and in whether a nested format ends in an empty text."""

    def visit_JoinedStr(self, node: ast.JoinedStr) -> ast.Call:
        self.generic_visit(node)
        parts = [part for part in node.values if not (isinstance(part, ast.Constant) and part.value == "")]
        return ast.Call(func=ast.Name("f-string"), args=parts, keywords=[])

    def visit_FormattedValue(self, node: ast.FormattedValue) -> ast.Call:
        self.generic_visit(node)
        spec = [] if node.format_spec is None else [node.format_spec]
        args = [node.value, ast.Constant(node.conversion), *spec]
        return ast.Call(func=ast.Name("f-value"), args=args, keywords=[])


def normalized_source(source: str) -> str:
    """A definition's source without its comments and formatting, its docstrings kept (a model reads a tool's).

    Written back by ``ast.unparse``, whose text is the same on every Python that runs a Host (its f-strings aside,
    ``_FormattedStrings``); ``ast.dump``'s is not. An indented definition is read under a block, since a text in it
    may start at column 0; a fragment no parser reads (a lambda inside a call) stays as it is.
    """
    try:
        tree = ast.parse(f"if True:\n{source}" if source[:1].isspace() else source)
    except SyntaxError:
        return source
    return ast.unparse(_FormattedStrings().visit(tree))


@dataclass(frozen=True)
class _Source:
    """One definition's source as Python read it, and the state of the file it was read from."""

    version: tuple[Any, ...]
    text: str

    @functools.cached_property
    def normalized(self) -> str:
        return normalized_source(self.text)


_SOURCES: dict[int, tuple[weakref.ref[Any], _Source]] = {}


def _source(value: Any) -> _Source:
    """The source of one class or callable, read once while it lives and its file stays as it was.

    Held by ``id()``, as a class may refuse hashing; its file counts, as autoreload edits a class in place.
    """
    version = _source_version(value)
    held = _SOURCES.get(id(value))
    if held is not None and held[0]() is value and held[1].version == version:
        return held[1]
    source = _Source(version, inspect.getsource(value))
    try:
        owner = weakref.ref(value, functools.partial(_forget_source, id(value)))
    except TypeError:
        return source
    _SOURCES[id(value)] = (owner, source)
    return source


def _forget_source(identity: int, owner: weakref.ref[Any]) -> None:
    held = _SOURCES.get(identity)
    if held is not None and held[0] is owner:
        del _SOURCES[identity]


def _source_version(value: Any) -> tuple[Any, ...]:
    read = inspect.unwrap(value)
    path = inspect.getfile(read)
    line = getattr(getattr(read, "__code__", None), "co_firstlineno", None)
    try:
        file = os.stat(path)
    except OSError:
        return path, line
    return path, line, file.st_mtime_ns, file.st_size


def callable_implementation_digest(value: Any) -> str:
    """Hash one callable's executable body without claiming closure identity."""
    return canonical_sha256(_callable_implementation_payload(value))


def identify_runtime(
    space: Any,
    configured: Any,
    *,
    engine_payload: _EnginePayload,
    resources: Mapping[str, Any] | None = None,
) -> RuntimeIdentity:
    """Identify a space and the executable result produced by one instantiation.

    A Host resource the result holds is identified by the name it was handed
    under, so the same code and values give the same identity whichever live
    objects (and whichever keys inside them) the Host built today.
    """
    context = _PayloadContext(
        engine_payload=engine_payload,
        resources=_resource_names(resources or {}),
    )
    configured_payload = _configured_payload(configured, context=context)
    return RuntimeIdentity(
        code_digest=canonical_sha256(
            {
                "space": context.value(space, seen=set()),
                "configured": configured_payload,
            }
        ),
        configured_behavior_digest=canonical_sha256(configured_payload),
    )


def fingerprint_effective_configuration(
    configured_behavior_digest: str,
    reached: list[tuple[str, Any]],
    bindings: list[tuple[str, str | None]] | None = None,
) -> str:
    """Hash reached behavior facts; callers own validation and typed boundaries."""
    ordered = sorted(reached, key=lambda item: item[0])
    paths = [path for path, _selected in ordered]
    duplicate = next(
        (path for index, path in enumerate(paths[1:], 1) if path == paths[index - 1]),
        None,
    )
    if duplicate is not None:
        raise IdentityUnavailableError(
            f"effective configuration contains duplicate path {duplicate!r}"
        )
    ordered_bindings = sorted(bindings or (), key=lambda item: item[0])
    binding_names = [name for name, _version in ordered_bindings]
    duplicate_binding = next(
        (
            name
            for index, name in enumerate(binding_names[1:], 1)
            if name == binding_names[index - 1]
        ),
        None,
    )
    if duplicate_binding is not None:
        raise IdentityUnavailableError(
            f"effective configuration contains duplicate binding {duplicate_binding!r}"
        )
    return canonical_sha256(
        {
            "configured_behavior_digest": configured_behavior_digest,
            "reached": [
                {"path": path, "selected": selected} for path, selected in ordered
            ],
            "uses": [
                {"name": name, "instance_version": version}
                for name, version in ordered_bindings
            ],
        }
    )


def _configured_payload(configured: Any, *, context: _PayloadContext) -> Any:
    """The runtime's identity: an engine object (a graph) by its exact shape,
    any other by its exact state where its state is values, and a built object
    that holds what is not a value by the space that built it (ADR 0021).

    An Agents SDK agent holds a tool that refers to itself, a model class the
    SDK made at run time and its client's pool: none of them a value. What it
    holds follows from the space's code, its recorded values and the Host's
    named resources, which the Resolution records, so it is known by those and
    its class, and a space that starts building another kind of thing moves it.
    """
    resource = context.resources.get(id(configured))
    if resource is not None:
        return {"resource": resource}
    payload = context.engine_payload(
        configured, address="graph", seen=set(), context=context
    )
    if payload is not _UNHANDLED:
        return payload
    if callable(getattr(configured, "cache_key", None)):
        # It states its own key, and so its own refusals: a forged tool stays refused.
        return context.value(configured, seen=set())
    try:
        return context.value(configured, seen=set())
    except IdentityUnavailableError:
        return {"built-by-space": _class_payload(type(configured))}


def _value_payload(
    value: Any, *, seen: set[int], context: _PayloadContext
) -> Any:
    if value is None:
        return value
    if isinstance(value, Enum):
        return {
            "enum": _class_payload(type(value)),
            "name": value.name,
            "value": context.value(value.value, seen=seen),
        }
    if type(value) in (bool, int, str):
        return value
    if type(value) is float:
        if not math.isfinite(value):
            raise IdentityUnavailableError(
                "exact identity is unavailable for a non-finite float"
            )
        return value
    if type(value) is bytes:
        return {"bytes": base64.b64encode(value).decode("ascii")}

    identity = id(value)
    resource = context.resources.get(identity)
    if resource is not None:
        return {"resource": resource}
    if identity in seen:
        raise IdentityUnavailableError(
            f"exact identity is unavailable for cyclic {_type_name(type(value))}"
        )
    seen.add(identity)
    try:
        payload = context.engine_payload(
            value, address="bound", seen=seen, context=context
        )
        if payload is not _UNHANDLED:
            return payload
        scalar = _scalar_subclass_value(value)
        if scalar is not None:
            kind, base_value = scalar
            return _subclass_payload(
                value,
                kind=kind,
                content=base_value,
                seen=seen,
                context=context,
            )
        if isinstance(value, Mapping):
            if not all(type(key) is str for key in value):
                raise IdentityUnavailableError(
                    "exact identity requires exact str keys in bound mappings"
                )
            entries = [
                [key, context.value(item, seen=seen)]
                for key, item in sorted(value.items())
            ]
            if type(value) is dict:
                return {"mapping": entries}
            return _subclass_payload(
                value,
                kind="mapping",
                content=entries,
                seen=seen,
                context=context,
            )
        if isinstance(value, list):
            items = [context.value(item, seen=seen) for item in value]
            if type(value) is list:
                return {"list": items}
            return _subclass_payload(
                value, kind="list", content=items, seen=seen, context=context
            )
        if isinstance(value, tuple):
            items = [context.value(item, seen=seen) for item in value]
            if type(value) is tuple:
                return {"tuple": items}
            return _subclass_payload(
                value, kind="tuple", content=items, seen=seen, context=context
            )
        if isinstance(value, (set, frozenset)):
            items = [context.value(item, seen=seen) for item in value]
            ordered = sorted(
                items,
                key=lambda item: json.dumps(
                    item, sort_keys=True, separators=(",", ":"), allow_nan=False
                ),
            )
            kind = "set" if isinstance(value, set) else "frozenset"
            if type(value) in (set, frozenset):
                return {kind: ordered}
            return _subclass_payload(
                value,
                kind=kind,
                content=ordered,
                seen=seen,
                context=context,
            )
        if isinstance(value, functools.partial):
            partial = {
                "func": context.value(value.func, seen=seen),
                "args": context.value(value.args, seen=seen),
                "keywords": context.value(value.keywords or {}, seen=seen),
            }
            if type(value) is functools.partial:
                return {"partial": partial}
            return _subclass_payload(
                value,
                kind="partial",
                content=partial,
                seen=seen,
                context=context,
            )
        if isinstance(value, MethodType):
            return {
                "method": _callable_payload(
                    value.__func__, seen=seen, context=context
                ),
                "instance": context.value(value.__self__, seen=seen),
            }
        if isinstance(value, FunctionType):
            return _callable_payload(value, seen=seen, context=context)
        if isinstance(value, type):
            if value in KNOWN_BUILTIN_TYPES:
                return {"built-in-type": KNOWN_BUILTIN_TYPES[value]}
            return _class_payload(value)
        cache_key = getattr(value, "cache_key", None)
        if callable(cache_key):
            return {
                "cache-keyed": _class_payload(type(value)),
                "key": context.value(cache_key(), seen=seen),
            }
        if isinstance(value, BaseModel):
            return {
                "model": _class_payload(type(value)),
                "state": context.value(value.model_dump(mode="json"), seen=seen),
            }
        if is_dataclass(value) and not isinstance(value, type):
            return {
                "dataclass": _class_payload(type(value)),
                "state": [
                    [field.name, context.value(getattr(value, field.name), seen=seen)]
                    for field in fields(value)
                ],
            }
        try:
            state = vars(value)
        except TypeError:
            state = None
        if state is not None:
            return {
                "object": _class_payload(type(value)),
                "state": _visible_instance_state(
                    value, seen=seen, context=context
                ),
            }
    finally:
        seen.remove(identity)
    raise IdentityUnavailableError(
        f"exact identity is unavailable for {_type_name(type(value))}; "
        "provide cache_key(), a Pydantic model, or a dataclass with exact state"
    )


def _scalar_subclass_value(value: Any) -> tuple[str, Any] | None:
    if isinstance(value, str):
        return "str", str.__str__(value)
    if isinstance(value, int):
        return "int", int.__int__(value)
    if isinstance(value, float):
        base_value = float.__float__(value)
        if not math.isfinite(base_value):
            raise IdentityUnavailableError(
                "exact identity is unavailable for a non-finite float"
            )
        return "float", base_value
    if isinstance(value, bytes):
        return "bytes", {"bytes": base64.b64encode(bytes(value)).decode("ascii")}
    return None


def _subclass_payload(
    value: Any,
    *,
    kind: str,
    content: Any,
    seen: set[int],
    context: _PayloadContext,
) -> Any:
    return {
        "subclass": _class_payload(type(value)),
        "base_kind": kind,
        "content": content,
        "state": _visible_instance_state(value, seen=seen, context=context),
    }


def _visible_instance_state(
    value: Any, *, seen: set[int], context: _PayloadContext
) -> Any:
    try:
        attributes = dict(vars(value))
    except TypeError:
        attributes = {}
    slots: list[list[Any]] = []
    for owner in type(value).__mro__:
        declared = owner.__dict__.get("__slots__", ())
        if isinstance(declared, str):
            declared = (declared,)
        for name in declared:
            if name in {"__dict__", "__weakref__"}:
                continue
            storage_name = _slot_storage_name(owner, name)
            descriptor = owner.__dict__.get(storage_name)
            if descriptor is None or not hasattr(descriptor, "__get__"):
                raise IdentityUnavailableError(
                    "exact identity cannot read declared slot "
                    f"{_type_name(owner)}.{name}"
                )
            try:
                slot_value = descriptor.__get__(value, type(value))
            except AttributeError as error:
                raise IdentityUnavailableError(
                    "exact identity cannot read declared slot "
                    f"{_type_name(owner)}.{name}"
                ) from error
            slots.append(
                [
                    f"{owner.__qualname__}.{name}",
                    context.value(slot_value, seen=seen),
                ]
            )
    return {
        "attributes": context.value(attributes, seen=seen),
        "slots": sorted(slots, key=lambda item: item[0]),
    }


def _slot_storage_name(owner: type[Any], declared: str) -> str:
    if declared.startswith("__") and not declared.endswith("__"):
        class_name = owner.__name__.lstrip("_")
        return f"_{class_name}{declared}" if class_name else declared
    return declared


def _callable_payload(
    value: Any, *, seen: set[int], context: _PayloadContext
) -> Any:
    defaults = context.value(getattr(value, "__defaults__", None), seen=seen)
    kwdefaults = context.value(getattr(value, "__kwdefaults__", None), seen=seen)
    closure = getattr(value, "__closure__", None)
    closure_payload = (
        [context.value(cell.cell_contents, seen=seen) for cell in closure]
        if closure
        else []
    )
    return {
        "callable": value.__qualname__,
        "implementation": _callable_implementation_payload(value),
        "defaults": defaults,
        "kwdefaults": kwdefaults,
        "closure": closure_payload,
    }


def _callable_implementation_payload(value: Any) -> Any:
    try:
        source = _source(value)
    except (OSError, TypeError):
        source = None
    if source is not None:
        return {"source": source.normalized}
    code = getattr(value, "__code__", None)
    if code is None:
        raise IdentityUnavailableError(
            f"exact identity is unavailable for callable {_type_name(type(value))}"
        )
    return {
        "bytecode_sha256": hashlib.sha256(
            marshal.dumps(_without_source_location(code))
        ).hexdigest()
    }


def _without_source_location(code: CodeType) -> CodeType:
    constants = tuple(
        _without_source_location(value) if isinstance(value, CodeType) else value
        for value in code.co_consts
    )
    return code.replace(
        co_filename="<runtime>",
        co_firstlineno=1,
        co_consts=constants,
    )


def _class_payload(value: type[Any]) -> Any:
    try:
        source = _source(value)
    except (OSError, TypeError) as error:
        raise IdentityUnavailableError(
            f"exact identity is unavailable for class {_type_name(value)}: its "
            "source could not be read. This usually means the class was "
            "defined at notebook/REPL top level (__main__), where Python "
            "cannot recover source text for identity hashing. Define this "
            "class in an importable module, not at notebook top level, so "
            "its code identity can be captured."
        ) from error
    if re.search(rf"\bclass\s+{re.escape(value.__name__)}\b", source.text) is None:
        raise IdentityUnavailableError(
            f"exact identity is unavailable for class {_type_name(value)}: "
            "source inspection returned a different definition. This can happen "
            "for notebook/REPL top-level classes. Define this class in an "
            "importable module so its code identity can be captured."
        )
    return {"class": value.__qualname__, "source": source.normalized}


def _type_name(value: type[Any]) -> str:
    return f"{value.__module__}.{value.__qualname__}"
