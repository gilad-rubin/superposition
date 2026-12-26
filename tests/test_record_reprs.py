from __future__ import annotations

from html import escape

import pytest

import sp
from sp.records import Actor, Decision, Grant, Manifest, Resolution


def resolution(
    *,
    chosen: dict[str, object] | None = None,
    defaulted: dict[str, object] | None = None,
    folded: dict[str, object] | None = None,
    record_id: str = "sp://manifest/resolution",
) -> Resolution:
    return Manifest.from_wire(
        {
            "id": record_id,
            "subject": "routing",
            "role": "resolution",
            "state": {
                "runnable": "sp://runnable/routing",
                "code_digest": "a" * 64,
                "configured_behavior_digest": "b" * 64,
                "effective_fingerprint": "c" * 64,
                "submitted": {},
                "chosen": chosen or {},
                "defaulted": defaulted or {},
                "folded": folded or {},
                "branches": [],
                "parameters": [],
            },
            "principal": "sp://actor/maya",
            "scope_id": "sp://scope/ops",
            "created_at": "2026-07-12T00:00:00+00:00",
        }
    ).as_resolution()


def decision(**overrides: object) -> Decision:
    values: dict[str, object] = {
        "id": "sp://decision/1234567890",
        "act": "instances.create",
        "subject": "knowledge-base/handbook-kb",
        "proposal": {"name": "handbook-kb"},
        "status": "pending",
        "proposed_by": "sp://actor/ingest-bot",
        "proposed_by_kind": "agent",
        "reason": "prepare the corpus",
        "option_targets": {"create": "sp://manifest/v1"},
        "created_at": "2026-07-12T00:00:00+00:00",
    }
    values.update(overrides)
    return Decision.model_validate(values)


def test_records_have_concise_deterministic_text_fallbacks() -> None:
    actor = Actor(
        id="sp://actor/maya",
        name="Maya",
        kind="human",
        role="operator",
        created_at="2026-07-12T00:00:00+00:00",
    )
    grant = Grant(act="resolutions.mint", scope_id="sp://scope/ops", effect="perform")
    first = resolution(chosen={"z": 3, "top_k": 2}, defaulted={"instruction": "cite"})
    second = resolution(defaulted={"instruction": "cite"}, chosen={"top_k": 2, "z": 3})

    assert repr(actor).startswith("⟨Actor id=")
    assert repr(grant).startswith("⟨Grant act=")
    assert "__pydantic" not in repr(actor)
    assert "top_k=2 (chosen)" in repr(first)
    assert repr(first) == repr(second)
    assert first._repr_html_() == second._repr_html_()
    assert repr(decision()).startswith("⟨Decision pending instances.create@12345678")


def test_resolution_html_uses_effective_values_and_all_provenance_sources() -> None:
    record = resolution(
        chosen={"top_k": 2},
        defaulted={"instruction": "cite"},
        folded={
            "threshold": {
                "value": 1,
                "layer": "sp://layer/ops-config@v2",
            }
        },
    )

    html = record._repr_html_()

    assert "Effective parameters" in html
    assert "top_k" in html and "chosen" in html
    assert "instruction" in html and "defaulted" in html
    assert "threshold" in html
    assert "folded:sp://layer/ops-config@v2" in html
    assert record.body_digest[:8] in html


def test_decision_html_lists_option_labels_with_their_act_and_target() -> None:
    record = decision(
        act="edges.upgrade",
        option_targets={
            "upgrade": "sp://manifest/v2",
            "keep": "sp://manifest/v1",
        },
    )

    html = record._repr_html_()

    assert "Options" in html
    assert "keep" in html and "upgrade" in html
    assert html.count("edges.upgrade") == 3
    assert "sp://manifest/v1" in html and "sp://manifest/v2" in html


def test_single_option_decision_is_honest_until_t17_carries_its_label() -> None:
    record = decision(
        option_targets={},
        to_manifest="sp://manifest/v1",
    )

    html = record._repr_html_()

    assert "1 option" in html
    assert "decide applies instances.create" in html
    assert "sp://manifest/v1" in html
    assert "No named options" not in html


def test_html_escapes_every_caller_controlled_interpolation_site() -> None:
    reason = "<script>reason()</script>"
    actor_name = "<script>actor()</script>"
    chosen_value = "<script>chosen()</script>"
    option_label = "<script>option()</script>"
    address = "sp://decision/<script>address()</script>"

    actor = Actor(
        id="sp://actor/x",
        name=actor_name,
        kind="agent",
        role="agent",
        created_at="now",
    )
    resolved = resolution(chosen={"payload": chosen_value})
    proposed = decision(
        id=address,
        reason=reason,
        proposed_by=actor_name,
        proposal={"payload": chosen_value},
        option_targets={option_label: "sp://manifest/<script>target()</script>"},
    )

    html = actor._repr_html_() + resolved._repr_html_() + proposed._repr_html_()

    for raw in (reason, actor_name, chosen_value, option_label, address):
        assert raw not in html
        assert escape(raw, quote=True) in html
    assert "<script>" not in html


def test_long_values_are_bounded_in_text_and_html() -> None:
    record = resolution(chosen={"payload": "x" * 10_000})

    text = repr(record)
    html = record._repr_html_()

    assert len(text) < 500
    assert len(html) < 5_000
    assert "…(+" in text and " chars)" in text
    assert "…(+" in html and " chars)" in html


@pytest.mark.integration
def test_record_repr_survives_its_session_and_world_closing() -> None:
    with sp.local.sandbox(operator="maya") as world:
        session = world.login()
        actor = session.me.actor
        session.close()

    assert "maya" in repr(actor)
    assert "maya" in actor._repr_html_()
