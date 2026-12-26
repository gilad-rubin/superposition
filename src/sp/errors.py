"""The sp error taxonomy — typed outcomes for every gate refusal (P4).

Six domain outcomes, one base. Every class constructs and reprs cleanly with
all optional fields absent: except-blocks match on types and read typed
attributes; nothing here requires subscripting a context dict to act.

The wire is unchanged: the gate still speaks the AARP refusal envelope
(`{"decision": false, "context": {...}}`) and its HTTP codes. The client
translates that envelope into these types exactly once, in
``Session._request``.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from sp.records import Decision

Json = dict[str, Any]


class SpError(Exception):
    """Base of the taxonomy: a gate interaction failed with this message.

    ``context`` optionally carries the raw refusal-envelope context exactly
    as the wire delivered it — kept for fidelity, never required reading:
    every subclass exposes what a caller acts on as typed attributes.
    """

    def __init__(self, message: str, *, context: Json | None = None) -> None:
        self.context = context
        super().__init__(message)


class AuthenticationError(SpError):
    """The credential is missing, invalid, revoked, or expired."""


class AuthorizationRefused(SpError):
    """A hard refusal: the acting actor may not perform this act here."""

    def __init__(
        self,
        message: str,
        *,
        actor: str | None = None,
        act: str | None = None,
        scope: str | None = None,
        missing: str | None = None,
        context: Json | None = None,
    ) -> None:
        self.actor = actor
        self.act = act
        self.scope = scope
        self.missing = missing
        super().__init__(message, context=context)


class ApprovalRequired(SpError):
    """The write parked as a pending Decision awaiting authority.

    ``decision`` is the typed pending Decision (id, act, options, subject) —
    the waiting state itself, ready to hand to ``decide()``.
    """

    def __init__(
        self,
        message: str,
        *,
        decision: Decision,
        context: Json | None = None,
    ) -> None:
        self.decision = decision
        super().__init__(message, context=context)


class StaleSubject(SpError):
    """A pinned write refused: the subject moved since the pin was taken.

    Names both manifests: ``current`` is the subject's manifest now,
    ``pinned`` is the one the write was pinned to.
    """

    def __init__(
        self,
        message: str,
        *,
        current: str | None = None,
        pinned: str | None = None,
        context: Json | None = None,
    ) -> None:
        self.current = current
        self.pinned = pinned
        super().__init__(message, context=context)


class SelfResolutionRefused(SpError):
    """Four-eyes: the actor that proposed this Decision may not resolve it.

    The scope demands a second pair of eyes for this act, so the Decision
    stays pending and someone else must apply it. ``decision`` names the
    Decision left waiting; ``proposed_by`` names the actor that proposed it
    (the same actor that just tried to resolve it).
    """

    def __init__(
        self,
        message: str,
        *,
        decision: str | None = None,
        proposed_by: str | None = None,
        context: Json | None = None,
    ) -> None:
        self.decision = decision
        self.proposed_by = proposed_by
        super().__init__(message, context=context)


class NotFound(SpError):
    """The named record, instance, or address does not exist."""


class Conflict(SpError):
    """The write conflicts with what is already recorded."""


class StoreMoved(Conflict):
    """Another process wrote this store's records since this one last read them (`sp.S3Records`): nothing was
    written; refresh, then write again.

    The store raises it, and a Session raises it again from the gate's 409 (its ``code`` is ``store_moved``), so a
    caller matches the type, never the words."""


class ReplayRefused(Conflict):
    """A recorded Resolution no longer replays on this code.

    The message says what moved (the space's code, its parameters, its
    content). The record stays true to the code that made it; the way
    forward is a new Resolution configured for this code. ``resolution``
    names the record that was asked for.
    """

    def __init__(
        self,
        message: str,
        *,
        resolution: str | None = None,
        context: Json | None = None,
    ) -> None:
        self.resolution = resolution
        super().__init__(message, context=context)


class RebuildRefused(Conflict):
    """A sealed release no longer builds on this code.

    The message names what the space refuses: a value the release seals (and
    the layer version that sealed it), a value the Host stated, or content the
    release does not seal. The release stays true to what was sealed; the way
    forward is a new release, sealed from a draft this code builds.
    ``release`` names the release that was asked for.
    """

    def __init__(
        self,
        message: str,
        *,
        release: str | None = None,
        context: Json | None = None,
    ) -> None:
        self.release = release
        super().__init__(message, context=context)


class CredentialDeliveredOnce(SpError):
    """A secret-minting act replayed: the receipt came back credential-less.

    The actor EXISTS (the original act committed), but its one-time
    credential crossed the wire exactly once on the original response and
    was lost with it — the gate stores replays with the secret already
    redacted and cannot re-derive it. Acting on this outcome:
    ``actors.renew_key``. ``actor`` is the existing actor's record.
    """

    def __init__(self, message: str, *, actor: Any, context: Json | None = None) -> None:
        self.actor = actor
        super().__init__(message, context=context)
