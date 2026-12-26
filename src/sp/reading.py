"""A world's records read where they are kept: no key, and never a write (ADR 0017).

A second deployment follows what the first decided: a production host moves only to the release its staging experts made
live, and runs no gate of its own. It reads the first's records where they are kept, a bucket's prefix or a folder.
Reading them takes what reading those objects takes, nothing more: whoever may read them holds every row already, and
a key is only a hash there. So a reading signs in as no one and grants nothing.

    with sp.read(sp.S3Records(bucket=..., prefix=..., client=...)) as reading:
        live = reading.live("atlas:prod")
        who = reading.decision(live.decision).resolved_by

A reading answers the read verbs a Session does, by the same names, from its own local index: the records as they
stood when it opened (the newest snapshot and the log after it, or a copy of a folder's database). It writes nothing
where it reads: its index is its own, and every put to the bucket is refused (`S3Records(writes=False)`).

A reading follows what is written after it opened (``refresh``): it reads the log entries past its position, one GET
each, takes them in as one batch and says the position it reached. Each verb answers from one position: a refresh
waits for the verb in flight, and a verb for the refresh.

    position = reading.refresh()        # every few seconds, on a server that follows another

It builds a runnable as a sealed release holds it (the layer versions and content the release seals) with the Host's
live parts, and never records anything:

    agent = reading.runnable("support-agent", space=support_agent_space)
    built = agent.rebuild(live.release, resources={"llm": llm, "lanes": lanes})
    built.runtime, built.release.id, built.layers
"""

from __future__ import annotations

import shutil
import sqlite3
import threading
import weakref
from collections.abc import Callable, Collection, Iterator, Mapping
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Any, TypeVar

from sp.api import Rebuilt, verify_space
from sp.errors import Conflict, NotFound
from sp.mint import rebuild_release, sealed_build, sealed_content
from sp.records import (
    Actor,
    Decision,
    Json,
    LiveDeployment,
    Manifest,
    RecordFilter,
    Runnable,
    ScopeTransfer,
)
from sp.store import GateRefusal, GateStore
from sp.store._base import temporary_folder
from sp.store._s3 import S3Records, records_for

T = TypeVar("T")


def read(where: str | Path | S3Records) -> Reading:
    """Read a world's records where they are kept: a folder, ``sp.S3Records`` or an ``s3://bucket/prefix`` URL."""
    return Reading(where)


class Reading:
    """One world's records as they stood when it opened, read with no key; ``close()`` drops its local index, and so
    does losing the last reference to it, or exit."""

    def __init__(self, where: str | Path | S3Records) -> None:
        records = records_for(where)
        self._lock = threading.RLock()
        self._folder = Path(where) if records is None else None
        self._remove_copy: Callable[[], Any] | None = None
        if records is not None:
            self._store = GateStore(records.reading())
        else:
            self._open_copy()
        self.decisions = _Decisions(self)
        self.releases = _Releases(self)

    @property
    def position(self) -> int | None:
        """The newest log entry this reading holds; a folder's world keeps no log (None)."""
        return None if self._store.records is None else self._store.records.position

    def refresh(self) -> int | None:
        """Take in what was written since this reading opened or last refreshed, and return the position reached.

        On S3 it reads only the entries after its position (one GET each, and one for the number not yet written)
        and takes them in at once; a folder's database is copied again whole, and has no position (None)."""
        with self._lock:
            if self._folder is None:
                return self._store.refresh()
            stale, remove_stale = self._store, self._remove_copy
            self._open_copy()
            stale.close()
            remove_stale()
            return None

    def _open_copy(self) -> None:
        with _copied(self._folder) as copy:
            self._store = GateStore(copy)
        self._remove_copy = weakref.finalize(self, shutil.rmtree, copy, ignore_errors=True)

    def live(self, name: str) -> LiveDeployment:
        """The release live for ``name`` and the decision that made it so (``NotFound``: never live)."""
        return self._answer(lambda: self._store.live(name))

    def decision(self, decision_id: str) -> Decision:
        return self._answer(lambda: self._store.get_decision(decision_id))

    def list_actors(self) -> list[Actor]:
        """Every actor, by id and name: who proposed and who decided."""
        return self._answer(lambda: self._store.list_actors())

    def resolve(self, identifier: str) -> Manifest:
        """One exact record (a Pin, a deployment's name), role-typed as ``Session.resolve`` answers it."""
        return Manifest.from_wire(self._answer(lambda: self._store.resolve(identifier)).model_dump(mode="json"))

    def content(self, version: str) -> Json:
        """The exact content an instance-version Pin holds (``InstanceHandle.content`` at that Pin)."""
        return self._answer(lambda: self._store.instance_content(version))

    def export_scope(self, scope: str) -> ScopeTransfer:
        """One scope's people (each key only its hash, as these records hold it), their rights in it and the decisions
        made in it, for another world to take in under one of its scopes (``Scopes.import_transfer``; ADR
        0027-a-scope-moves-in-with-its-people). ``scope`` is its path (``/atlas``) or id; ``NotFound``: none."""

        def export() -> ScopeTransfer:
            found = scope if scope.startswith("sp://scope/") else next(
                (each.id for each in self._store.list_scopes(include_retired=True)
                 if each.display_path == "/" + scope.strip("/")),
                None,
            )
            if found is None:
                raise ValueError(f"no scope at {scope!r} in these records")
            return self._store.export_scope_transfer(found)

        return self._answer(export)

    def runnable(
        self,
        name: str,
        *,
        space: Callable[..., Any],
        ref: str | None = None,
        aliases: Collection[str] = (),
    ) -> _Runnable:
        """One registered runnable bound to this code's ``space`` (``Session.runnable``), to build what a sealed
        release holds for it; a row that names ``space`` in no way ``verify_space`` accepts refuses with
        ``Conflict``."""
        record = self._answer(lambda: self._store.get_runnable(name))
        verify_space(record, space, ref=ref, aliases=aliases)
        return _Runnable(self, record, space)

    def _records(self, record_filter: RecordFilter) -> list[Json]:
        result = self._answer(lambda: self._store.query(record_filter, include_records=True))
        return [row.payload for row in result.records if row.payload is not None]

    def _answer(self, call: Callable[[], T]) -> T:
        """One verb, answered from one position, with the store's refusals as a Session raises them: a missing record
        is `NotFound`, an inconsistent one `Conflict`."""
        with self._lock:
            try:
                return call()
            except GateRefusal as error:
                raise Conflict(str(error)) from error
            except ValueError as error:
                raise NotFound(str(error)) from error

    def close(self) -> None:
        with self._lock:
            self._store.close()
            if self._remove_copy is not None:
                self._remove_copy()

    def __enter__(self) -> Reading:
        return self

    def __exit__(self, *exception: object) -> None:
        self.close()


class _Decisions:
    """``Session.decisions``' read: decisions narrowed by act, status and subject."""

    def __init__(self, reading: Reading) -> None:
        self._reading = reading

    def list(self, *, act: str | None = None, status: str | None = None, subject: str | None = None) -> list[Decision]:
        return [
            Decision.model_validate(payload)
            for payload in self._reading._records(
                RecordFilter(record="decision", act=act, status=status, subject=subject)
            )
        ]

    def get(self, decision_id: str) -> Decision:
        return self._reading.decision(decision_id)


class _Runnable:
    """A registered runnable read with no key: it builds what a sealed release holds and records nothing."""

    def __init__(self, reading: Reading, record: Runnable, space: Callable[..., Any]) -> None:
        self._reading = reading
        self.runnable = record
        self.space = space

    def rebuild(
        self,
        release: str | Manifest,
        *,
        values: Json | None = None,
        uses: Mapping[str, str | None] | None = None,
        resources: Mapping[str, Any] | None = None,
        retirable: Collection[str] = (),
    ) -> Rebuilt:
        """This runnable as a sealed release holds it, with no key and nothing minted
        (ADR 0023): the layer versions the release seals for it, folded root
        to the release's scope as ``configure(scope=)`` folds the current ones, so no layer moved, made or pinned since
        the seal moves it. ``values`` are the Host's own and fill only fields no sealed layer owns; ``uses`` binds each
        content name to the release's material of the name given; ``resources`` are the Host's live objects.

        When the release seals the runnable's build (``releases.seal(builds=)``), every value that build recorded,
        defaults included, is stated: a default this code moved since the seal moves nothing, a setting new to it takes
        its default, one it no longer reads is dropped, and ``Rebuilt.moved`` names each (ADR
        0026-a-release-seals-what-its-runnables-were-built-with).

        ``retirable`` names the settings of a part the release may switch off: one the space does not reach is dropped.
        A value the space refuses (one the release seals, or the Host's), or content the release does not seal,
        refuses with ``RebuildRefused`` naming it: a new release, sealed from a draft this code builds, is the way
        forward.
        """
        sealed = self._reading.resolve(release if isinstance(release, str) else release.id)
        name = self.runnable.name
        fold = self._reading._answer(lambda: self._reading._store.fold_for_release(sealed.id, name))
        built = sealed_build(sealed, name)
        runtime, draft, moved = rebuild_release(
            self.space,
            sealed,
            fold,
            runnable=name,
            values=values,
            bindings=sealed_content(self.space, sealed, uses, resolve=self._reading.resolve),
            resources=resources,
            built=None if built is None else self._reading.resolve(built).as_resolution(),
            retirable=retirable,
        )
        return Rebuilt(runnable=self.runnable, release=sealed, fold=fold, draft=draft, runtime=runtime, moved=moved)


class _Releases:
    """``Session.releases``' read: every sealed release."""

    def __init__(self, reading: Reading) -> None:
        self._reading = reading

    def list(self) -> list[Manifest]:
        return [
            Manifest.from_wire(payload)
            for payload in self._reading._records(RecordFilter(record="manifest", role="release"))
        ]


@contextmanager
def _copied(folder: Path) -> Iterator[Path]:
    """A folder world's database copied whole (SQLite's backup, its WAL included) beside its content, read in place;
    kept when the block opens it, removed when it can't."""
    database = folder / "gate.db"
    if not database.is_file():
        raise RuntimeError(f"gate is not initialized: {folder}; run gate init first")
    with temporary_folder("sp-reading-") as copy:
        with closing(sqlite3.connect(database)) as source, closing(sqlite3.connect(copy / "gate.db")) as target:
            source.backup(target)
        blobs = folder / "blobs"
        if blobs.is_dir():
            (copy / "blobs").symlink_to(blobs.resolve(), target_is_directory=True)
        else:
            (copy / "blobs").mkdir()
        yield copy
