"""The ``sp`` command: parse argv, speak the SDK, print one shaped outcome.

One seam, deliberately: every verb calls the public SDK (``connect`` →
``login`` → ``Session``) and nothing deeper. The CLI adds no authority, no
cache, no local source tree — the only file it ever writes is the one
``get --output`` names.
"""

from __future__ import annotations

import argparse
import difflib
import json
import os
import sys
from collections.abc import Mapping, Sequence
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import dataclass
from pathlib import Path
from typing import Any, TextIO

import sp
from sp._cli.render import (
    EXIT_AUTHENTICATION,
    EXIT_OK,
    EXIT_USAGE,
    NextCommand,
    Outcome,
    Refusal,
    command,
    emit,
    emit_refusal,
    fields_block,
    indented_json,
    table,
    translate,
    usage,
)
from sp.address import format_address, parse_address

Json = dict[str, Any]


@dataclass
class Console:
    """Where this invocation reads and writes, and which mode it speaks."""

    stdout: TextIO
    stderr: TextIO
    stdin: TextIO
    tty: bool
    machine: bool
    argv: list[str]
    env: Mapping[str, str]


@dataclass
class Context:
    """One authenticated invocation: the Session plus its console."""

    session: sp.Session
    gate: str
    console: Console


# --------------------------------------------------------------------------
# Argument surface


class _Parser(argparse.ArgumentParser):
    """argparse, minus the sys.exit: a usage error is a typed Refusal.

    Machine mode promises one JSON object and an empty stderr — that has to
    hold for "you forgot --scope" exactly as it holds for a Gate refusal.
    """

    def error(self, message: str) -> Any:  # type: ignore[override]
        raise usage(
            f"{message} (see `{self.prog} --help`)",
            next=[
                NextCommand(
                    "read the usage", ("sp", *self.prog.split()[1:], "--help")
                )
            ],
        )


def build_parser() -> argparse.ArgumentParser:
    connection = _Parser(add_help=False)
    connection.add_argument(
        "--gate",
        default=argparse.SUPPRESS,
        metavar="URL",
        help="gate address; overrides SP_GATE_URL",
    )
    connection.add_argument(
        "--json",
        action="store_true",
        default=argparse.SUPPRESS,
        help="emit the JSON envelope even on a terminal",
    )

    parser = _Parser(
        prog="sp",
        parents=[connection],
        description=(
            "Read and govern Superposition Instances. Connection comes from "
            "SP_GATE_URL and SP_API_KEY."
        ),
    )
    verbs = parser.add_subparsers(dest="verb", required=True)

    def verb(name: str, help_text: str) -> argparse.ArgumentParser:
        return verbs.add_parser(
            name, parents=[connection], help=help_text, description=help_text
        )

    verb("whoami", "Show the acting Actor and the channel that proved it.")
    verb("grants", "Show the acting Actor's own Grants.")

    verb("actors", "List the Actors registered in this Gate.")
    permissions = verb("permissions", "Show another Actor's effective Grants.")
    permissions.add_argument("actor", metavar="ACTOR")
    verb("scopes", "List the Gate's Scope tree.")

    actor_add = verb("actor-add", "Add an Actor from a fresh role bundle.")
    actor_add.add_argument("name", metavar="NAME")
    actor_add.add_argument("--kind", required=True, choices=("human", "agent"))
    actor_add.add_argument(
        "--role", required=True, choices=("operator", "expert", "agent")
    )
    actor_add.add_argument("--reason", required=True, help="why this Actor is added")

    actor_revoke = verb("actor-revoke", "Revoke an Actor and its descendants.")
    actor_revoke.add_argument("actor", metavar="ACTOR")
    actor_revoke.add_argument(
        "--reason", required=True, help="why this Actor is revoked"
    )

    actor_grant = verb("actor-grant", "Add one attenuated Grant to an Actor.")
    actor_grant.add_argument("actor", metavar="ACTOR")
    actor_grant.add_argument("--act", required=True)
    actor_grant.add_argument(
        "--effect", required=True, choices=("perform", "propose")
    )
    actor_grant.add_argument("--scope", required=True, metavar="SCOPE")
    actor_grant.add_argument("--expires-at", metavar="ISO-8601")
    actor_grant.add_argument(
        "--attributes",
        metavar="JSON",
        help="host data to carry with the Grant, as a JSON object",
    )
    actor_grant.add_argument(
        "--reason", required=True, help="why this Grant is added"
    )

    listing = verb("list", "List the Instances one Scope governs.")
    listing.add_argument("--scope", required=True, metavar="ADDRESS")
    listing.add_argument("--kind", metavar="KIND")
    listing.add_argument("--limit", type=int, metavar="N")

    showing = verb("show", "Show one Instance's version, Pin, Scope and content.")
    showing.add_argument("address", metavar="ADDRESS")

    history = verb("history", "Show an Instance's Versions and Content Revisions.")
    history.add_argument("address", metavar="ADDRESS")

    getting = verb("get", "Print one Instance's raw content on stdout.")
    getting.add_argument("address", metavar="ADDRESS")
    getting.add_argument(
        "--text",
        action="store_true",
        help='unwrap content that is exactly {"text": <str>}',
    )
    getting.add_argument("--output", metavar="FILE", help="write the content here")

    for name, help_text in (
        ("publish", "Publish a whole document as the next Version."),
        ("propose", "Park a whole-document publication as a pending Decision."),
    ):
        write = verb(name, help_text)
        write.add_argument("address", metavar="ADDRESS")
        payload = write.add_mutually_exclusive_group(required=True)
        payload.add_argument(
            "--content", metavar="FILE", help="a whole JSON object ('-' for stdin)"
        )
        payload.add_argument(
            "--text",
            metavar="FILE",
            help='raw text, wrapped as {"text": ...} (\'-\' for stdin)',
        )
        write.add_argument("--reason", required=True, help="why this change happens")
        write.add_argument(
            "--yes", action="store_true", help="skip the confirmation prompt"
        )
        write.add_argument(
            "--dry-run",
            action="store_true",
            help="parse, reconstruct and diff; write nothing",
        )

    editing = verb(
        "edit", "Change one sentence of a text document, or open it in $EDITOR."
    )
    editing.add_argument("address", metavar="ADDRESS")
    editing.add_argument(
        "--find", metavar="OLD", help="the exact text to replace; exactly one match"
    )
    replacement = editing.add_mutually_exclusive_group()
    replacement.add_argument(
        "--with", dest="replacement", metavar="NEW", help="what takes its place"
    )
    replacement.add_argument(
        "--with-stdin",
        action="store_true",
        help=(
            "read the replacement text from stdin, minus one trailing "
            "newline (heredocs, multiline)"
        ),
    )
    editing.add_argument("--reason", required=True, help="why this change happens")
    editing.add_argument(
        "--yes", action="store_true", help="skip the confirmation prompt"
    )
    editing.add_argument(
        "--dry-run", action="store_true", help="reconstruct and diff; write nothing"
    )

    verb("pending", "List the Decisions waiting on the acting Actor.")

    decision = verb("decision", "Show one Decision.")
    decision.add_argument("address", metavar="ADDRESS")

    return parser


# --------------------------------------------------------------------------
# Addresses, payloads, content shapes


def _address(value: str, console: Console, *, expect: str | None = None) -> str:
    """Accept the canonical spelling only; a near miss names its correction."""
    try:
        parsed = parse_address(value)
    except ValueError:
        raise usage(
            f"not an address: {value!r}; addresses read "
            "'sp://<kind>/<name>[@<selector>]'"
        ) from None
    canonical = format_address(parsed.kind, parsed.name, parsed.selector)
    if not value.startswith("sp://"):
        corrected = [canonical if token == value else token for token in console.argv]
        raise usage(
            f"addresses are canonical: write {canonical}, not {value!r}",
            next=[NextCommand("re-run with the canonical address", command(corrected))],
        )
    if expect is not None and parsed.kind != expect:
        raise usage(
            f"expected an sp://{expect}/… address; got {value!r}",
        )
    return canonical


def _attributes(value: str | None) -> Json:
    """Parse ``--attributes``: a JSON object, opaque to sp, or nothing."""
    if value is None:
        return {}
    try:
        parsed = json.loads(value)
    except ValueError:
        raise usage(
            f"--attributes is not JSON: {value!r}; write a JSON object, "
            'for example \'{"quota": 10}\''
        ) from None
    if not isinstance(parsed, dict):
        raise usage(
            "--attributes must be a JSON object, not "
            f"{type(parsed).__name__}; write '{{\"quota\": 10}}'"
        )
    return parsed


def _is_text_document(content: Any) -> bool:
    """The shape-based, kind-agnostic text convention: exactly {"text": str}."""
    return (
        isinstance(content, dict)
        and set(content) == {"text"}
        and isinstance(content["text"], str)
    )


def _read_source(source: str, console: Console) -> str:
    if source == "-":
        return console.stdin.read()
    try:
        return Path(source).read_text(encoding="utf-8")
    except OSError as error:
        raise usage(f"cannot read {source}: {error.strerror or error}") from None


def _payload(args: argparse.Namespace, console: Console) -> Json:
    if args.text is not None:
        return {"text": _read_source(args.text, console)}
    text = _read_source(args.content, console)
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError as error:
        raise usage(f"--content must hold one JSON object: {error}") from None
    if not isinstance(parsed, dict):
        raise usage(
            f"--content must hold one JSON object; {args.content} holds a "
            f"{type(parsed).__name__}"
        )
    return parsed


def _render_content(content: Json, *, unwrap: bool) -> str:
    """The bytes `get` prints: the raw text, or the whole document as JSON."""
    if unwrap:
        # Exactly the stored characters — adding a newline here would edit the
        # document on every read/write round trip.
        return str(content["text"])
    return json.dumps(content, indent=2, sort_keys=True, ensure_ascii=False) + "\n"


def _diff_lines(current: Json | None, proposed: Json, *, address: str) -> list[str]:
    """A unified diff of what the Gate is being asked to replace."""
    both_text = (
        current is not None
        and _is_text_document(current)
        and _is_text_document(proposed)
    )
    if both_text:
        before = str(current["text"]).splitlines()
        after = str(proposed["text"]).splitlines()
    else:
        before = (
            []
            if current is None
            else json.dumps(current, indent=2, sort_keys=True).splitlines()
        )
        after = json.dumps(proposed, indent=2, sort_keys=True).splitlines()
    return list(
        difflib.unified_diff(
            before,
            after,
            fromfile=f"{address} (current)",
            tofile=f"{address} (proposed)",
            lineterm="",
        )
    )


def _document_payload_kind(session: sp.Session, kind: str) -> bool:
    """Whether this Kind carries content at all — the Gate's own restriction."""
    try:
        return session.kind(kind).family == "document-payload"
    except sp.NotFound:
        return False


def _resolved(handle: sp.InstanceHandle) -> str:
    return format_address(
        handle.instance.kind, handle.instance.name, f"v{handle.version.version}"
    )


# --------------------------------------------------------------------------
# Verbs


def _whoami(args: argparse.Namespace, context: Context) -> Outcome:
    identity = context.session.me
    actor = identity.actor
    data = {
        "actor": {
            "id": actor.id,
            "name": actor.name,
            "kind": actor.kind,
            "role": actor.role,
            "sponsor": actor.sponsor,
        },
        "channel": identity.channel,
        "gate": context.gate,
    }
    lines = fields_block(
        [
            ("actor", f"{actor.name} ({actor.kind})"),
            ("id", actor.id),
            ("role", actor.role),
            ("sponsor", actor.sponsor),
            ("channel", identity.channel),
            ("gate", context.gate),
        ]
    )
    return Outcome(data=data, lines=lines)


def _grants(args: argparse.Namespace, context: Context) -> Outcome:
    grants = context.session.my_grants()
    data = {
        "actor": context.session.me.actor.id,
        "grants": [
            {
                "act": grant.act,
                "effect": grant.effect,
                "scope": grant.scope_id,
                "expires_at": grant.expires_at,
            }
            for grant in grants
        ],
    }
    lines = table(
        ["ACT", "EFFECT", "SCOPE", "EXPIRES"],
        [
            [grant.act, grant.effect, grant.scope_id, grant.expires_at or "—"]
            for grant in grants
        ],
    )
    return Outcome(data=data, lines=lines)


def _actor_data(actor: sp.Actor) -> Json:
    return {
        "id": actor.id,
        "name": actor.name,
        "kind": actor.kind,
        "role": actor.role,
        "sponsor": actor.sponsor,
        "expires_at": actor.expires_at,
        "revoked_at": actor.revoked_at,
        "created_at": actor.created_at,
    }


def _grant_data(grant: sp.Grant) -> Json:
    return {
        "act": grant.act,
        "effect": grant.effect,
        "scope": grant.scope_id,
        "expires_at": grant.expires_at,
        "attributes": grant.attributes,
    }


def _actors(args: argparse.Namespace, context: Context) -> Outcome:
    actors = context.session.list_actors()
    return Outcome(
        data={"count": len(actors), "actors": [_actor_data(actor) for actor in actors]},
        lines=table(
            ["ACTOR", "NAME", "KIND", "ROLE", "STATUS"],
            [
                [
                    actor.id,
                    actor.name,
                    actor.kind,
                    actor.role,
                    "revoked" if actor.revoked_at else "active",
                ]
                for actor in actors
            ],
        ),
    )


def _permissions(args: argparse.Namespace, context: Context) -> Outcome:
    actor_id = _address(args.actor, context.console, expect="actor")
    grants = context.session.permissions(actor_id)
    return Outcome(
        data={
            "actor": actor_id,
            "grants": [_grant_data(grant) for grant in grants],
        },
        lines=table(
            ["ACT", "EFFECT", "SCOPE", "EXPIRES"],
            [
                [grant.act, grant.effect, grant.scope_id, grant.expires_at or "—"]
                for grant in grants
            ],
        ),
    )


def _scopes(args: argparse.Namespace, context: Context) -> Outcome:
    scopes = context.session.scopes.list()
    return Outcome(
        data={
            "count": len(scopes),
            "scopes": [
                {
                    "id": scope.id,
                    "path": scope.display_path,
                    "parent": scope.parent_id,
                }
                for scope in scopes
            ],
        },
        lines=table(
            ["SCOPE", "PATH", "PARENT"],
            [
                [scope.id, scope.display_path, scope.parent_id or "—"]
                for scope in scopes
            ],
        ),
    )


def _actor_add(args: argparse.Namespace, context: Context) -> Outcome:
    created = context.session.actors.add(
        name=args.name,
        kind=args.kind,
        role=args.role,
        reason=args.reason,
    )
    # The CLI is the requested delivery surface. Credential remains redacted
    # from repr/str and the Gate can never replay it after this response.
    credential = created.reveal_credential()
    data = {"actor": _actor_data(created.actor), "credential": credential}
    lines = fields_block(
        [
            ("actor", created.actor.id),
            ("name", created.actor.name),
            ("kind", created.actor.kind),
            ("role", created.actor.role),
            ("credential", credential),
        ]
    )
    return Outcome(
        data=data,
        lines=lines,
        hint="save the credential now; the Gate will not deliver it again",
    )


def _actor_revoke(args: argparse.Namespace, context: Context) -> Outcome:
    actor_id = _address(args.actor, context.console, expect="actor")
    actor = context.session.revoke_actor(actor_id, reason=args.reason)
    return Outcome(
        data={"actor": _actor_data(actor)},
        lines=fields_block(
            [("actor", actor.id), ("name", actor.name), ("revoked", actor.revoked_at)]
        ),
    )


def _actor_grant(args: argparse.Namespace, context: Context) -> Outcome:
    actor_id = _address(args.actor, context.console, expect="actor")
    scope = _address(args.scope, context.console, expect="scope")
    grant = sp.Grant(
        act=args.act,
        effect=args.effect,
        scope_id=scope,
        expires_at=args.expires_at,
        attributes=_attributes(args.attributes),
    )
    context.session.grant(actor_id, grant, reason=args.reason)
    return Outcome(
        data={"actor": actor_id, "grant": _grant_data(grant)},
        lines=fields_block(
            [
                ("actor", actor_id),
                ("act", grant.act),
                ("effect", grant.effect),
                ("scope", grant.scope_id),
                ("expires", grant.expires_at),
                ("attributes", json.dumps(grant.attributes, sort_keys=True)),
            ]
        ),
    )


def _list(args: argparse.Namespace, context: Context) -> Outcome:
    scope = _address(args.scope, context.console, expect="scope")
    if args.limit is not None and args.limit < 1:
        raise usage("--limit must be at least 1")
    instances = context.session.instances.list(kind=args.kind, scope=scope)
    if args.limit is not None:
        instances = instances[: args.limit]
    data = {
        "scope": scope,
        "kind": args.kind,
        "count": len(instances),
        "instances": [
            {
                "address": instance.address,
                "kind": instance.kind,
                "name": instance.name,
                "scope": instance.scope_id,
                "current": instance.current_manifest,
                "created_at": instance.created_at,
            }
            for instance in instances
        ],
    }
    lines = table(
        ["ADDRESS", "KIND", "CREATED"],
        [
            [instance.address, instance.kind, instance.created_at]
            for instance in instances
        ],
    )
    return Outcome(data=data, lines=lines)


def _show(args: argparse.Namespace, context: Context) -> Outcome:
    address = _address(args.address, context.console)
    handle = context.session.instances.select(address)
    version = handle.version
    carries_content = _document_payload_kind(context.session, handle.instance.kind)
    content = handle.content() if carries_content else None
    data = {
        "address": handle.address,
        "kind": handle.instance.kind,
        "name": handle.instance.name,
        "scope": version.scope_id,
        "version": version.version,
        "resolved": _resolved(handle),
        "pin": handle.pin,
        "by": version.by,
        "by_kind": version.by_kind,
        "reason": version.reason,
        "authorized_by": version.authorized_by,
        "created_at": version.created_at,
        "content_available": carries_content,
        "content": content,
    }
    lines = fields_block(
        [
            ("address", handle.address),
            ("kind", handle.instance.kind),
            ("scope", version.scope_id),
            ("resolved", _resolved(handle)),
            ("pin", handle.pin),
            ("by", f"{version.by} ({version.by_kind})"),
            ("reason", version.reason),
            ("authorized by", version.authorized_by),
            ("created", version.created_at),
        ]
    )
    if carries_content:
        lines += ["content:", *indented_json(content)]
    else:
        lines.append(
            f"content:  — (kind {handle.instance.kind!r} carries no document payload)"
        )
    return Outcome(data=data, lines=lines)


def _history(args: argparse.Namespace, context: Context) -> Outcome:
    address = _address(args.address, context.console)
    handle = context.session.instances.select(address)
    entries = []
    for record in handle.history():
        entry = {
            "role": record.role,
            "pin": record.id,
            "version": record.version,
            "by": record.principal,
            "reason": record.state.get("reason"),
            "created_at": record.created_at,
        }
        if record.role == "content-revision":
            entry["revision"] = record.revision
            entry["content_digest"] = record.content_digest
        entries.append(entry)
    lines = table(
        ["ROLE", "VERSION", "CREATED", "REASON"],
        [
            [
                str(entry["role"]),
                f"v{entry['version']}"
                + (f".r{entry['revision']}" if "revision" in entry else ""),
                str(entry["created_at"]),
                str(entry["reason"] or "—"),
            ]
            for entry in entries
        ],
    )
    return Outcome(
        data={"address": handle.address, "history": entries}, lines=lines
    )


def _get(args: argparse.Namespace, context: Context) -> Outcome:
    address = _address(args.address, context.console)
    handle = context.session.instances.select(address)
    content = handle.content()
    if args.text and not _is_text_document(content):
        shape = (
            sorted(content) if isinstance(content, dict) else type(content).__name__
        )
        raise usage(
            f"--text unwraps content that is exactly {{'text': <str>}}; "
            f"{_resolved(handle)} holds {shape}",
            hint="drop --text to read the whole JSON document",
        )
    rendered = _render_content(content, unwrap=args.text)
    if args.output is None:
        return Outcome(raw=rendered)
    target = Path(args.output)
    try:
        target.write_text(rendered, encoding="utf-8")
    except OSError as error:
        raise usage(f"cannot write {args.output}: {error.strerror or error}") from None
    data = {
        "address": handle.address,
        "resolved": _resolved(handle),
        "pin": handle.pin,
        "output": str(target),
        "bytes": len(rendered.encode("utf-8")),
        "text": bool(args.text),
    }
    lines = fields_block(
        [
            ("wrote", str(target)),
            ("resolved", _resolved(handle)),
            ("pin", handle.pin),
        ]
    )
    return Outcome(data=data, lines=lines)


def _confirm(console: Console, question: str) -> bool:
    console.stdout.write(question)
    console.stdout.flush()
    answer = console.stdin.readline().strip().lower()
    return answer in {"y", "yes"}


def _write(args: argparse.Namespace, context: Context, *, park: bool) -> Outcome:
    console = context.console
    address = _address(args.address, console)
    proposed = _payload(args, console)
    handle = context.session.instances.select(address)
    current = (
        handle.content()
        if _document_payload_kind(context.session, handle.instance.kind)
        else None
    )
    diff = _diff_lines(current, proposed, address=_resolved(handle))
    verb, done = ("propose", "parked") if park else ("publish", "published")

    if args.dry_run:
        return Outcome(
            data={
                "dry_run": True,
                "would": verb,
                "address": handle.address,
                "resolved": _resolved(handle),
                "pin": handle.pin,
                "changed": bool(diff),
                "diff": diff,
            },
            lines=[
                *(diff or ["(no content change)"]),
                "",
                f"dry run: nothing was {done}",
            ],
        )

    if not args.yes:
        if console.machine:
            raise Refusal(
                "ConfirmationRequired",
                f"{verb} needs confirmation; off a terminal that means --yes",
                exit_code=EXIT_USAGE,
                fields={"diff": diff},
                hint="review the diff, then re-run with --yes",
                next=[
                    NextCommand(
                        f"{verb} without the prompt", command([*console.argv, "--yes"])
                    )
                ],
            )
        for line in diff or ["(no content change)"]:
            console.stdout.write(line + "\n")
        question = f"{verb} to {handle.address} from {_resolved(handle)}? [y/N] "
        if not _confirm(console, question):
            raise Refusal(
                "Aborted",
                f"{verb} aborted at the confirmation prompt; nothing was written",
                exit_code=EXIT_USAGE,
            )

    if park:
        return _parked(handle, handle.propose(content=proposed, reason=args.reason))
    return _published(handle, handle.publish(content=proposed, reason=args.reason))


def _parked(handle: sp.InstanceHandle, decision: sp.Decision) -> Outcome:
    data = {
        "parked": decision.id,
        "act": decision.act,
        "status": decision.status,
        "subject": decision.subject,
        "target": decision.to_manifest,
        "from": _resolved(handle),
        "reason": decision.reason,
    }
    lines = fields_block(
        [
            ("parked", decision.id),
            ("act", decision.act),
            ("status", decision.status),
            ("from", _resolved(handle)),
            ("target", decision.to_manifest),
        ]
    )
    return Outcome(
        data=data,
        lines=lines,
        hint="nothing changed yet — the Decision is waiting for authority",
        next=[
            NextCommand("read the parked Decision", command(["decision", decision.id]))
        ],
    )


def _published(handle: sp.InstanceHandle, version: sp.InstanceVersion) -> Outcome:
    resolved = format_address(version.kind, version.instance, f"v{version.version}")
    data = {
        "published": resolved,
        "address": handle.address,
        "version": version.version,
        "pin": version.id,
        "parent": version.parent,
        "reason": version.reason,
        "authorized_by": version.authorized_by,
    }
    lines = fields_block(
        [
            ("published", resolved),
            ("pin", version.id),
            ("parent", version.parent),
            ("reason", version.reason),
        ]
    )
    return Outcome(data=data, lines=lines)


def _publish(args: argparse.Namespace, context: Context) -> Outcome:
    return _write(args, context, park=False)


def _propose(args: argparse.Namespace, context: Context) -> Outcome:
    return _write(args, context, park=True)


def _edit(args: argparse.Namespace, context: Context) -> Outcome:
    # Imported here, not at module scope: `edit` speaks the helpers defined
    # above, so the two modules can only meet once this one is built.
    from sp._cli.edit import edit

    return edit(args, context)


def _pending(args: argparse.Namespace, context: Context) -> Outcome:
    items = context.session.pending()
    entries = [
        {
            "act": item.act,
            "decision": item.decision,
            "subject": item.subject,
            "sentence": item.sentence,
            "binding_status": item.binding_status,
            "options": [option.name for option in item.options],
        }
        for item in items
    ]
    lines = table(
        ["ACT", "SUBJECT", "DECISION"],
        [[entry["act"], entry["subject"], entry["decision"]] for entry in entries],
    )
    return Outcome(data={"count": len(entries), "pending": entries}, lines=lines)


def _decision(args: argparse.Namespace, context: Context) -> Outcome:
    address = _address(args.address, context.console, expect="decision")
    decision = context.session.decisions.get(address)
    proposal = decision.proposal
    data = {
        "id": decision.id,
        "act": decision.act,
        "subject": decision.subject,
        "status": decision.status,
        "scope": decision.scope_id,
        "proposed_by": decision.proposed_by,
        "proposed_by_kind": decision.proposed_by_kind,
        "reason": decision.reason,
        "from_manifest": decision.from_manifest,
        "to_manifest": decision.to_manifest,
        "created_at": decision.created_at,
        "resolved_by": decision.resolved_by,
        "resolved_reason": decision.resolved_reason,
        "resolved_at": decision.resolved_at,
        "proposal": (
            proposal.model_dump(mode="json")
            if hasattr(proposal, "model_dump")
            else proposal
        ),
    }
    lines = fields_block(
        [
            ("decision", decision.id),
            ("act", decision.act),
            ("status", decision.status),
            ("subject", decision.subject),
            ("proposed by", f"{decision.proposed_by} ({decision.proposed_by_kind})"),
            ("reason", decision.reason),
            ("from", decision.from_manifest),
            ("to", decision.to_manifest),
            ("resolved by", decision.resolved_by),
        ]
    )
    return Outcome(data=data, lines=lines)


_VERBS = {
    "whoami": _whoami,
    "grants": _grants,
    "actors": _actors,
    "permissions": _permissions,
    "scopes": _scopes,
    "actor-add": _actor_add,
    "actor-revoke": _actor_revoke,
    "actor-grant": _actor_grant,
    "list": _list,
    "show": _show,
    "history": _history,
    "get": _get,
    "publish": _publish,
    "propose": _propose,
    "edit": _edit,
    "pending": _pending,
    "decision": _decision,
}


# --------------------------------------------------------------------------
# Entry


def _connect(
    args: argparse.Namespace, env: Mapping[str, str]
) -> tuple[str, sp.World, sp.Credential]:
    """The one connection contract: two env vars, one optional override."""
    url = getattr(args, "gate", None) or env.get("SP_GATE_URL")
    if not url:
        raise usage("no gate: set SP_GATE_URL in the environment or pass --gate URL")
    key = env.get("SP_API_KEY")
    if not key:
        raise Refusal(
            "AuthenticationError",
            "no credential: set SP_API_KEY in the environment",
            exit_code=EXIT_AUTHENTICATION,
            hint="the Gate authenticates every verb, reads included",
        )
    return url, sp.connect(url), sp.Credential(key)


def main(
    argv: Sequence[str] | None = None,
    *,
    stdout: TextIO | None = None,
    stderr: TextIO | None = None,
    stdin: TextIO | None = None,
    env: Mapping[str, str] | None = None,
    tty: bool | None = None,
) -> int:
    """Run one ``sp`` invocation; return the process exit code.

    Tests drive this directly with injected argv, stdio and environment —
    the console script is the same call with the process's own.
    """
    arguments = list(sys.argv[1:] if argv is None else argv)
    out = sys.stdout if stdout is None else stdout
    err = sys.stderr if stderr is None else stderr
    source = sys.stdin if stdin is None else stdin
    environment = os.environ if env is None else env

    is_tty = tty if tty is not None else bool(getattr(out, "isatty", lambda: False)())
    machine = ("--json" in arguments) or not is_tty

    parser = build_parser()
    with redirect_stdout(out), redirect_stderr(err):
        try:
            args = parser.parse_args(arguments)
        except Refusal as refusal:
            return emit_refusal(refusal, machine=machine, stdout=out, stderr=err)
        except SystemExit as stopped:  # --help said its piece and stopped here
            return int(stopped.code or EXIT_OK)

    console = Console(
        stdout=out,
        stderr=err,
        stdin=source,
        tty=is_tty,
        machine=machine,
        argv=arguments,
        env=environment,
    )
    address = getattr(args, "address", None)
    world: sp.World | None = None
    try:
        url, world, credential = _connect(args, environment)
        session = world.login(credential)
        outcome = _VERBS[args.verb](args, Context(session, url, console))
        return emit(outcome, machine=console.machine, stdout=out)
    except Refusal as refusal:
        return emit_refusal(refusal, machine=console.machine, stdout=out, stderr=err)
    except Exception as error:  # every outcome is typed; a traceback is never one
        return emit_refusal(
            translate(error, address=address, argv=arguments),
            machine=console.machine,
            stdout=out,
            stderr=err,
        )
    finally:
        if world is not None:
            world.close()


if __name__ == "__main__":  # pragma: no cover - the console script is the door
    raise SystemExit(main())
