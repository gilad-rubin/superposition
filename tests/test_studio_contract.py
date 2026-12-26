"""U1/U2/U4 — the studio source obeys its review-enforced laws, by grep.

These are the contract's mechanical falsifiers over studio/src:
- zero alignui imports (U1's grep-verifiable clause);
- the hub's cards and the kind page render the SAME Instances component
  (the one-widget law, import-path enforced);
- widgets never fetch — src/lib/gate.ts is the single network boundary and
  speaks only the sanctioned seams (U4: no per-screen endpoints);
- no kind knowledge in the UI: kind names never appear in studio source
  (the register-a-new-kind falsifier's precondition).
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import get_args

import pytest

from sp.records import ParameterKind
from studio.dev.seed import DEFAULT_DATA_DIR, dev_data_dir

pytestmark = pytest.mark.unit

STUDIO_SRC = Path(__file__).resolve().parents[1] / "studio" / "src"


def gate_routes() -> list[object]:
    """The core Gate's route table, built over a throwaway data dir."""
    import tempfile

    from sp.gate import create_app, init_gate

    with tempfile.TemporaryDirectory() as directory:
        data_dir = Path(directory) / "gate"
        init_gate(data_dir, operator="maya")
        return list(create_app(data_dir).routes)


def _sources() -> dict[Path, str]:
    files = [
        path
        for suffix in ("*.ts", "*.tsx", "*.css")
        for path in STUDIO_SRC.rglob(suffix)
    ]
    assert files, f"studio sources not found under {STUDIO_SRC}"
    return {path: path.read_text(encoding="utf-8") for path in files}


def test_zero_alignui_imports() -> None:
    offenders = [
        path for path, text in _sources().items() if "alignui" in text.lower()
    ]
    assert offenders == [], f"alignui appears in: {offenders}"


def test_hub_and_kind_page_mount_the_same_instances_component() -> None:
    hub = (STUDIO_SRC / "screens" / "hub.tsx").read_text(encoding="utf-8")
    kind = (STUDIO_SRC / "screens" / "kind.tsx").read_text(encoding="utf-8")
    needle = 'import { Instances } from "@/kit/instances"'
    assert needle in hub, "hub does not mount the kit Instances widget"
    assert needle in kind, "the kind page does not mount the kit Instances widget"
    # And no sibling implementation exists anywhere in the kit.
    instance_widgets = [
        path
        for path in (STUDIO_SRC / "kit").glob("*.tsx")
        if "instance" in path.stem
    ]
    assert instance_widgets == [STUDIO_SRC / "kit" / "instances.tsx"]


def test_gate_client_is_the_only_fetch_boundary() -> None:
    fetchers = [
        path
        for path, text in _sources().items()
        if re.search(r"\bfetch\(", text)
    ]
    assert fetchers == [STUDIO_SRC / "lib" / "gate.ts"], (
        "network calls outside the gate client: "
        f"{[str(p) for p in fetchers if p.name != 'gate.ts']}"
    )


def _gate_client_calls() -> list[tuple[str, str]]:
    """Every request() call site in gate.ts as (METHOD, route template).

    Route templates are exact: `${expr}` interpolations normalize to `{}`,
    everything else is the literal path. A call site whose method or path is
    NOT a literal cannot be parsed — the parity assertion below turns that
    into a failure instead of an invisible endpoint (review R3).
    """
    text = (STUDIO_SRC / "lib" / "gate.ts").read_text(encoding="utf-8")
    call_sites = len(re.findall(r"request<", text)) - len(
        re.findall(r"function request<", text)
    )
    parsed = re.findall(
        r'request<[^>]*>\(\s*"(GET|POST|PUT|PATCH|DELETE)",\s*("[^"]*"|`[^`]*`)',
        text,
    )
    calls = [
        (method, re.sub(r"\$\{[^}]*\}", "{}", raw[1:-1])) for method, raw in parsed
    ]
    assert call_sites == len(calls), (
        f"{call_sites - len(calls)} request() call site(s) do not use a "
        "literal method + path — dynamic endpoints are unenumerable and "
        "therefore forbidden"
    )
    return calls


#: The seams the CORE Gate serves (U15). Anything else — a new literal route, a sub-path
#: smuggled under an allowed prefix, a dynamic endpoint — fails.
CORE_GATE_SEAMS = {
    ("POST", "/query"),
    ("GET", "/pending"),
    ("GET", "/kinds"),
    ("GET", "/kinds/{}"),
    ("GET", "/resolve"),
    ("GET", "/traces"),
    ("GET", "/traces/{}"),
    ("GET", "/decisions/{}"),
    ("POST", "/decisions/{}/apply"),
    ("GET", "/runnables"),
    ("GET", "/manifests/{}/test-set"),
    ("POST", "/test-sets/{}/retire"),
    ("GET", "/session/me"),
    ("POST", "/session/logout"),
}

#: The seams the DEV HOST COMPOSITION serves (studio/dev/seed.py's
#: `attach_dev_doors`), mounted on the same app so the bundle's paths never
#: move. Chat and explore joined this list in #22: exploring instantiates a
#: space and chatting runs one, and the Gate does neither (ADR 0009).
DEV_HOST_SEAMS = {
    ("GET", "/chat"),
    ("POST", "/chat"),
    ("GET", "/explore"),
    ("GET", "/graphs"),
    ("GET", "/evaluations"),
    ("GET", "/evaluations/compare"),
}

SANCTIONED_SEAMS = CORE_GATE_SEAMS | DEV_HOST_SEAMS


def test_gate_client_speaks_only_the_sanctioned_seams() -> None:
    text = (STUDIO_SRC / "lib" / "gate.ts").read_text(encoding="utf-8")
    # Exactly ONE raw fetch exists in gate.ts — the request() implementation
    # itself. The file is the boundary, not an exemption zone (review R3).
    assert len(re.findall(r"\bfetch\(", text)) == 1, (
        "gate.ts must contain exactly one raw fetch — the request() "
        "implementation; anything else bypasses the seam enumeration"
    )
    assert "/instances/select" not in text
    calls = _gate_client_calls()
    assert calls, "no request() call sites found — the parser went stale"
    assert set(calls) == SANCTIONED_SEAMS, (
        f"seam drift — unsanctioned: {sorted(set(calls) - SANCTIONED_SEAMS)}; "
        f"vanished: {sorted(SANCTIONED_SEAMS - set(calls))}"
    )


def test_the_core_gate_serves_no_dev_host_seam() -> None:
    """#22: the bundle's paths are stable; who serves them is not.

    Every DEV_HOST_SEAM is ABSENT from a core `create_app` — a route table
    that grows one of them back means the Gate started instantiating spaces
    or running host code again. The live 404 (and the package-boundary
    witness behind it) is `tests/test_gate_package_boundary.py`.
    """
    core_routes = {
        (method, route.path)
        for route in gate_routes()
        for method in getattr(route, "methods", set()) or set()
    }
    assert not (core_routes & DEV_HOST_SEAMS), (
        "the core Gate serves dev-host seams: "
        f"{sorted(core_routes & DEV_HOST_SEAMS)}"
    )
    # ... and it still serves every core seam the bundle speaks.
    assert CORE_GATE_SEAMS - {
        (method, re.sub(r"\{[^}]*\}", "{}", path)) for method, path in core_routes
    } == set()


def test_session_write_surface_is_enumerated() -> None:
    """Every non-GET seam the studio can reach is listed here, derived from
    the CODE: a new write cannot appear without changing this set."""
    writes = {call for call in _gate_client_calls() if call[0] != "GET"}
    assert writes == {
        ("POST", "/query"),  # the read-by-POST filter seam, listed for honesty
        ("POST", "/decisions/{}/apply"),
        ("POST", "/chat"),
        ("POST", "/test-sets/{}/retire"),
        ("POST", "/session/logout"),
    }


def test_trace_surfaces_mount_the_same_trace_events_component() -> None:
    """U10/U15: one implementation of the recorded-events surface."""
    story = (STUDIO_SRC / "kit" / "trace-story.tsx").read_text(encoding="utf-8")
    needle = 'import { TraceEvents } from "@/kit/trace-events"'
    assert needle in story, "the Spans view does not mount the kit TraceEvents widget"
    trace_widgets = sorted(
        path.name for path in (STUDIO_SRC / "kit").glob("*.tsx") if "trace" in path.stem
    )
    assert trace_widgets == ["trace-events.tsx", "trace-story.tsx"]


def test_one_versions_surface() -> None:
    """U13/U15: one implementation of the version-history/ship surface."""
    screen = (STUDIO_SRC / "screens" / "instance.tsx").read_text(encoding="utf-8")
    assert 'import { Versions } from "@/kit/versions"' in screen
    version_widgets = [
        path.name for path in (STUDIO_SRC / "kit").glob("*.tsx") if "version" in path.stem
    ]
    assert version_widgets == ["versions.tsx"]
    # Flipping a deployment is the EXISTING decision write — the ship surface
    # composes DecisionCard, never a second apply path.
    versions = (STUDIO_SRC / "kit" / "versions.tsx").read_text(encoding="utf-8")
    assert 'import { DecisionCard } from "@/kit/decision-card"' in versions


def test_chat_page_and_test_panel_mount_the_same_chat_widget() -> None:
    """U11's import-path law: ChatWidget is ONE implementation."""
    needle = 'import { ChatWidget } from "@/kit/chat"'
    chat_page = (STUDIO_SRC / "screens" / "chat.tsx").read_text(encoding="utf-8")
    detail = (STUDIO_SRC / "screens" / "instance.tsx").read_text(encoding="utf-8")
    assert needle in chat_page, "the Chat page does not mount the kit ChatWidget"
    assert needle in detail, "the test panel does not mount the kit ChatWidget"
    chat_widgets = [
        path.name for path in (STUDIO_SRC / "kit").glob("*.tsx") if "chat" in path.stem
    ]
    assert chat_widgets == ["chat.tsx"]
    # Its operator events pane is U10's ONE events surface.
    chat = (STUDIO_SRC / "kit" / "chat.tsx").read_text(encoding="utf-8")
    assert 'import { TraceEvents } from "@/kit/trace-events"' in chat


def test_run_surfaces_mount_the_same_run_form() -> None:
    """U12/U15: one implementation of the explore-derived form surface."""
    run_screen = (STUDIO_SRC / "screens" / "run.tsx").read_text(encoding="utf-8")
    assert 'import { RunForm } from "@/kit/run-form"' in run_screen
    run_widgets = [
        path.name for path in (STUDIO_SRC / "kit").glob("*.tsx") if "run" in path.stem
    ]
    assert run_widgets == ["run-form.tsx"]


def test_run_form_branches_on_every_parameter_kind() -> None:
    """L-9: the form's dispatch MIRRORS sp's one vocabulary, member for member.

    `sp.records.ParameterKind` is the single list; this is its guard, not a
    generated file — the TSX must carry a branch for every member, must not
    branch on a kind outside it, and must name any other kind out loud instead
    of dropping it into a control that misrepresents it.
    """
    form = (STUDIO_SRC / "kit" / "run-form.tsx").read_text(encoding="utf-8")
    kinds = set(get_args(ParameterKind))
    assert kinds, "ParameterKind lost its members"
    branched = set(re.findall(r'^\s*case "([^"]+)":', form, flags=re.MULTILINE))
    assert branched == kinds, (
        f"run-form.tsx is missing a branch for {sorted(kinds - branched)}; "
        f"it branches on non-vocabulary kinds {sorted(branched - kinds)}"
    )
    # The fallback is visible and NAMES the kind — never a silent textarea.
    assert re.search(r"^\s*default: \{", form, flags=re.MULTILINE), (
        "the kind dispatch has no fallback branch"
    )
    assert "unsupported parameter kind: {parameter.kind}" in form, (
        "the fallback must name the kind it cannot render"
    )
    assert 'role="alert"' in form, "the unsupported-kind notice must be visible"


def test_graph_view_iframe_is_sandboxed_and_one_implementation() -> None:
    """U14/G14-4: the graph frame hosts visualize() output at an opaque
    origin — allow-scripts only, never allow-same-origin."""
    graph_view = (STUDIO_SRC / "kit" / "graph-view.tsx").read_text(encoding="utf-8")
    assert 'sandbox="allow-scripts"' in graph_view
    assert "allow-same-origin" not in graph_view
    graph_widgets = [
        path.name for path in (STUDIO_SRC / "kit").glob("*.tsx") if "graph" in path.stem
    ]
    assert graph_widgets == ["graph-view.tsx"]
    library = (STUDIO_SRC / "screens" / "library.tsx").read_text(encoding="utf-8")
    assert 'import { GraphView } from "@/kit/graph-view"' in library


def test_no_kind_knowledge_in_studio_source() -> None:
    # Kind names must never be spelled in the UI; kinds arrive as data. The
    # WIRE grammar is allowed: decision acts (test-sets.admit-golden) and the
    # gate's own verb paths (/test-sets/{instance}/retire, the
    # /manifests/{id}/test-set read) are runbook vocabulary, not kind
    # knowledge — they never select behavior by a registered kind's name.
    wire_grammar = re.compile(
        r"test-sets\.[a-z-]+|/test-sets/|/test-set`"
    )
    banned = re.compile(r"knowledge-base|product-variant|test-set")
    offenders = [
        path
        for path, text in _sources().items()
        if banned.search(wire_grammar.sub("", text))
    ]
    assert offenders == [], f"kind names hardcoded in: {offenders}"


def test_dev_seeder_is_confined_to_its_dev_data_directory(tmp_path: Path) -> None:
    nested = DEFAULT_DATA_DIR / "review-world"
    assert dev_data_dir(nested) == nested.resolve()

    with pytest.raises(ValueError, match="Studio dev seeding is confined"):
        dev_data_dir(tmp_path / "outside-studio-dev")
