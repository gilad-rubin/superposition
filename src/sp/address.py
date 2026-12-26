"""THE address grammar: ``sp://kind/name[@selector]`` — documented here, only here.

Every record address in superposition is one string form: the ``sp://``
scheme, the record's kind (``scope``, ``manifest``, ``decision``, ``actor``,
``edge``, ``runnable``, or an instance kind such as ``knowledge-base`` or
``layer``), the record's name, and an optional ``@selector`` narrowing to one
version (``@v2``) or one tag (``@prod``). Examples:

    sp://scope/root
    sp://knowledge-base/stale-demo-kb
    sp://layer/base-config@v2
    sp://layer/base-config@prod
    sp://manifest/6f0c…            (content-addressed records)
    sp://decision/8a1b…            (minted decision ids)

No other module may assemble these strings by hand — ``format_address`` is
the single assembly point and ``parse_address`` the single parser. Typed
refs (``ScopeRef`` / ``InstanceRef`` / ``VersionRef``) carry the same
coordinates as objects; every SDK parameter that accepts an address accepts
them (record / ref / str — isinstance-dispatched, never duck-typed).
"""

from __future__ import annotations

from dataclasses import dataclass

SCHEME = "sp://"


def format_address(kind: str, name: str, selector: str | None = None) -> str:
    """Assemble one address in the grammar — the only assembly point."""
    if not kind or "/" in kind or "@" in kind:
        raise ValueError(f"address kind may not be empty or contain '/', '@': {kind!r}")
    if not name:
        raise ValueError("address name may not be empty")
    base = f"{SCHEME}{kind}/{name}"
    if selector is None:
        return base
    if not selector or "@" in selector:
        raise ValueError(f"address selector may not be empty or contain '@': {selector!r}")
    return f"{base}@{selector}"


@dataclass(frozen=True)
class Address:
    """One parsed address: kind, name, optional selector."""

    kind: str
    name: str
    selector: str | None = None

    def __str__(self) -> str:
        return format_address(self.kind, self.name, self.selector)


def parse_address(text: str) -> Address:
    """Parse one address string; the ``sp://`` scheme is canonical, a bare
    ``kind/name[@selector]`` is accepted as the same grammar without it."""
    body = text.removeprefix(SCHEME)
    if not body or body != body.strip():
        raise ValueError(f"invalid address: {text!r}")
    base, marker, selector = body.partition("@")
    if marker and (not selector or "@" in selector):
        raise ValueError(f"invalid address: {text!r}")
    kind, slash, name = base.partition("/")
    if not slash or not kind or not name or "/" in name:
        raise ValueError(f"invalid address: {text!r}")
    return Address(kind=kind, name=name, selector=selector if marker else None)


@dataclass(frozen=True)
class ScopeRef:
    """A typed reference to one scope node, by its registered id."""

    id: str

    def __post_init__(self) -> None:
        parsed = parse_address(self.id)
        if parsed.kind != "scope" or parsed.selector is not None:
            raise ValueError(f"not a scope address: {self.id!r}")

    @property
    def address(self) -> str:
        return self.id


@dataclass(frozen=True)
class InstanceRef:
    """A typed reference to one registered instance (its current identity)."""

    kind: str
    name: str

    @property
    def address(self) -> str:
        return format_address(self.kind, self.name)

    def at(self, version: int) -> VersionRef:
        """Narrow to one exact version number: ``base.at(1)`` → ``@v1``."""
        return VersionRef(self.kind, self.name, f"v{int(version)}")

    def at_tag(self, tag: str) -> VersionRef:
        """Narrow to a named tag: ``base.at_tag("prod")`` → ``@prod``."""
        return VersionRef(self.kind, self.name, tag)


@dataclass(frozen=True)
class VersionRef:
    """A typed reference to one instance at one selector (version or tag)."""

    kind: str
    name: str
    selector: str

    @property
    def address(self) -> str:
        return format_address(self.kind, self.name, self.selector)


def describe_ref(value: object) -> str:
    """Name a ref/record's kind for wrong-kind refusals."""
    if isinstance(value, ScopeRef):
        return f"a scope ref ({value.address})"
    if isinstance(value, VersionRef):
        return f"a version ref ({value.address})"
    if isinstance(value, InstanceRef):
        return f"an instance ref ({value.address})"
    return f"a {type(value).__name__}"
