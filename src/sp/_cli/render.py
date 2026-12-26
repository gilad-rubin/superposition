"""Output shaping for ``sp``: one envelope for machines, plain text for humans.

Two laws live here, and nowhere else:

- **Machine mode** (piped, or ``--json``) writes exactly one JSON object to
  stdout and leaves stderr empty. **Human mode** writes the outcome to stdout
  and every refusal to stderr. ``get`` is the one exemption — raw content is
  the point of the verb, so it never wears an envelope.
- **A refusal keeps its type.** ``translate`` maps each ``sp.errors`` outcome
  to its exit code carrying the fields a caller acts on — never a traceback,
  never a generic rewording.
"""

from __future__ import annotations

import json
import shlex
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any, TextIO

from sp.address import format_address, parse_address
from sp.errors import (
    ApprovalRequired,
    AuthenticationError,
    AuthorizationRefused,
    Conflict,
    CredentialDeliveredOnce,
    NotFound,
    SpError,
    StaleSubject,
)

SCHEMA_VERSION = 1

EXIT_OK = 0
EXIT_UNEXPECTED = 1
EXIT_USAGE = 2
EXIT_NOT_FOUND = 3
EXIT_AUTHENTICATION = 4
EXIT_AUTHORIZATION = 5
EXIT_APPROVAL_REQUIRED = 6
EXIT_STALE_SUBJECT = 7
EXIT_CONFLICT = 8
EXIT_CREDENTIAL_DELIVERED_ONCE = 9


@dataclass(frozen=True)
class NextCommand:
    """One runnable follow-up: what it does, and the argv that does it."""

    action: str
    argv: tuple[str, ...]

    def as_json(self) -> dict[str, Any]:
        return {"action": self.action, "argv": list(self.argv)}

    def as_line(self) -> str:
        return f"next: {shlex.join(self.argv)}   # {self.action}"


@dataclass
class Outcome:
    """One verb's requested outcome, ready for either output mode."""

    data: dict[str, Any] = field(default_factory=dict)
    lines: list[str] = field(default_factory=list)
    hint: str | None = None
    next: list[NextCommand] = field(default_factory=list)
    # Set by `get`: these bytes ARE the answer, in both modes.
    raw: str | None = None


class Refusal(Exception):
    """A refused verb, typed and exit-coded — printable in either mode."""

    def __init__(
        self,
        error_type: str,
        message: str,
        *,
        exit_code: int,
        fields: dict[str, Any] | None = None,
        hint: str | None = None,
        next: Sequence[NextCommand] = (),
    ) -> None:
        super().__init__(message)
        self.error_type = error_type
        self.message = message
        self.exit_code = exit_code
        self.fields = dict(fields or {})
        self.hint = hint
        self.next = list(next)


def usage(
    message: str,
    *,
    hint: str | None = None,
    next: Sequence[NextCommand] = (),
    error_type: str = "Usage",
) -> Refusal:
    return Refusal(
        error_type, message, exit_code=EXIT_USAGE, hint=hint, next=list(next)
    )


def command(argv: Sequence[str]) -> tuple[str, ...]:
    """The copy-pasteable form of an argv tail: ``sp`` plus the arguments."""
    return ("sp", *argv)


def _current_address(address: str) -> str:
    """Drop any ``@vN`` selector: the address that always means "as it is now"."""
    parsed = parse_address(address)
    return format_address(parsed.kind, parsed.name)


def translate(
    error: Exception, *, address: str | None, argv: Sequence[str]
) -> Refusal:
    """Map one SDK outcome onto its exit code, keeping its typed fields."""
    if isinstance(error, ApprovalRequired):
        decision = error.decision
        return Refusal(
            "ApprovalRequired",
            str(error),
            exit_code=EXIT_APPROVAL_REQUIRED,
            fields={
                "decision": {
                    "id": decision.id,
                    "act": decision.act,
                    "status": decision.status,
                    "subject": decision.subject,
                }
            },
            hint=(
                "this credential proposes here rather than performs; the write "
                "is parked as a Decision, not lost"
            ),
            next=[
                NextCommand(
                    "read the parked Decision", command(["decision", decision.id])
                )
            ],
        )
    if isinstance(error, StaleSubject):
        steps = []
        if address is not None:
            # Both follow-ups must speak the MUTABLE address: re-reading (or
            # re-running against) the pin that just went stale never succeeds.
            current = _current_address(address)
            steps.append(
                NextCommand("read the current version", command(["show", current]))
            )
            steps.append(
                NextCommand(
                    "re-run against the current version",
                    command(
                        [current if token == address else token for token in argv]
                    ),
                )
            )
        return Refusal(
            "StaleSubject",
            str(error),
            exit_code=EXIT_STALE_SUBJECT,
            fields={"current": error.current, "pinned": error.pinned},
            hint=(
                "the subject moved after this write was pinned; "
                "re-read it and reapply"
            ),
            next=steps,
        )
    if isinstance(error, NotFound):
        return Refusal(
            "NotFound",
            str(error),
            exit_code=EXIT_NOT_FOUND,
            hint="nothing is registered at that address in this Gate",
            next=[
                NextCommand(
                    "list what a Scope governs",
                    command(["list", "--scope", "sp://scope/root"]),
                )
            ],
        )
    if isinstance(error, AuthenticationError):
        return Refusal(
            "AuthenticationError",
            str(error),
            exit_code=EXIT_AUTHENTICATION,
            hint="SP_API_KEY is missing, invalid, revoked, or expired",
            next=[NextCommand("check the credential", command(["whoami"]))],
        )
    if isinstance(error, AuthorizationRefused):
        return Refusal(
            "AuthorizationRefused",
            str(error),
            exit_code=EXIT_AUTHORIZATION,
            fields={
                "actor": error.actor,
                "act": error.act,
                "scope": error.scope,
                "missing": error.missing,
            },
            hint="the Gate refused this act for the acting actor",
            next=[NextCommand("review your own authority", command(["grants"]))],
        )
    if isinstance(error, Conflict):
        steps = (
            [
                NextCommand(
                    "read the subject's current state", command(["show", address])
                )
            ]
            if address is not None
            else []
        )
        return Refusal(
            "Conflict",
            str(error),
            exit_code=EXIT_CONFLICT,
            hint="the write conflicts with what is already recorded",
            next=steps,
        )
    if isinstance(error, CredentialDeliveredOnce):
        actor = error.actor
        return Refusal(
            "CredentialDeliveredOnce",
            str(error),
            exit_code=EXIT_CREDENTIAL_DELIVERED_ONCE,
            fields={
                "actor": {
                    "id": actor.id,
                    "name": actor.name,
                    "kind": actor.kind,
                    "role": actor.role,
                }
            },
            hint=(
                "the Actor exists, but the Gate cannot replay its credential; "
                "revoke it before adding a replacement"
            ),
            next=[
                NextCommand(
                    "revoke the credential-less Actor",
                    command(
                        [
                            "actor-revoke",
                            actor.id,
                            "--reason",
                            "credential delivered once and lost; replacing the actor",
                        ]
                    ),
                )
            ],
        )
    if isinstance(error, SpError):
        return Refusal("SpError", str(error), exit_code=EXIT_UNEXPECTED)
    return Refusal(type(error).__name__, str(error), exit_code=EXIT_UNEXPECTED)


def emit(outcome: Outcome, *, machine: bool, stdout: TextIO) -> int:
    """Write one requested outcome; return the process exit code."""
    if outcome.raw is not None:
        stdout.write(outcome.raw)
        return EXIT_OK
    if machine:
        envelope: dict[str, Any] = {
            "schema_version": SCHEMA_VERSION,
            "status": "ok",
            "data": outcome.data,
        }
        if outcome.hint is not None:
            envelope["hint"] = outcome.hint
        if outcome.next:
            envelope["next"] = [step.as_json() for step in outcome.next]
        stdout.write(json.dumps(envelope) + "\n")
        return EXIT_OK
    for line in outcome.lines:
        stdout.write(line + "\n")
    if outcome.hint is not None:
        stdout.write(f"hint: {outcome.hint}\n")
    for step in outcome.next:
        stdout.write(step.as_line() + "\n")
    return EXIT_OK


def emit_refusal(
    refusal: Refusal, *, machine: bool, stdout: TextIO, stderr: TextIO
) -> int:
    """Write one refusal; return its typed exit code."""
    fields = {key: value for key, value in refusal.fields.items() if value is not None}
    if machine:
        envelope: dict[str, Any] = {
            "schema_version": SCHEMA_VERSION,
            "status": "error",
            "error": {"type": refusal.error_type, "message": refusal.message, **fields},
        }
        if refusal.hint is not None:
            envelope["hint"] = refusal.hint
        if refusal.next:
            envelope["next"] = [step.as_json() for step in refusal.next]
        stdout.write(json.dumps(envelope) + "\n")
        return refusal.exit_code
    stderr.write(f"error: {refusal.error_type}: {refusal.message}\n")
    for key, value in fields.items():
        rendered = value if isinstance(value, str) else json.dumps(value)
        stderr.write(f"  {key}: {rendered}\n")
    if refusal.hint is not None:
        stderr.write(f"hint: {refusal.hint}\n")
    for step in refusal.next:
        stderr.write(step.as_line() + "\n")
    return refusal.exit_code


# --------------------------------------------------------------------------
# Human-mode shapes


def fields_block(pairs: Sequence[tuple[str, Any]]) -> list[str]:
    """Aligned ``label  value`` lines; None reads as an em dash, never 'None'."""
    width = max((len(label) for label, _ in pairs), default=0)
    lines = []
    for label, value in pairs:
        rendered = "—" if value is None else str(value)
        lines.append(f"{label.ljust(width)}  {rendered}")
    return lines


def table(headers: Sequence[str], rows: Sequence[Sequence[str]]) -> list[str]:
    """A plain aligned table; an empty result says so rather than printing air."""
    if not rows:
        return ["(none)"]
    widths = [
        max(len(headers[column]), *(len(row[column]) for row in rows))
        for column in range(len(headers))
    ]

    def row_line(cells: Sequence[str]) -> str:
        return "  ".join(
            cells[column].ljust(widths[column]) for column in range(len(headers))
        ).rstrip()

    return [row_line(headers), *(row_line(row) for row in rows)]


def indented_json(payload: Any, *, prefix: str = "  ") -> list[str]:
    text = json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False)
    return [prefix + line for line in text.splitlines()]
