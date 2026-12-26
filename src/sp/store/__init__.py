"""SQLite persistence for the Gate's registries, manifest spine, and decisions.

The package split of the old single-module ``sp/store.py`` (T10, P13 move 5).
This ``__init__`` re-exports the exact module-level name set the old module
had — public names AND the private module-level helpers — so every existing
``from sp.store import X`` keeps working unchanged.
"""

from __future__ import annotations

# --- import-parity block ---------------------------------------------------
# The pre-split module exposed its own imports as module attributes; the
# package keeps the exact same runtime name set (T10 contract item 3).
import hashlib as hashlib
import json as json
import secrets as secrets
import sqlite3 as sqlite3
from collections.abc import (
    Callable as Callable,
    Iterable as Iterable,
    Iterator as Iterator,
)
from contextlib import closing as closing
from dataclasses import dataclass as dataclass
from datetime import datetime as datetime, timezone as timezone
from pathlib import Path as Path
from typing import Any as Any, Literal as Literal, TypeVar as TypeVar
from uuid import uuid4 as uuid4

from sp.authz import (
    AuthorizationAction as AuthorizationAction,
    AuthorizationRequest as AuthorizationRequest,
    AuthorizationResource as AuthorizationResource,
    AuthorizationResponse as AuthorizationResponse,
    AuthorizationSubject as AuthorizationSubject,
    PolicyDecisionPoint as PolicyDecisionPoint,
)
from sp.identity import (
    fingerprint_effective_configuration as fingerprint_effective_configuration,
)
from sp.records import (
    Actor as Actor,
    AnswerTrace as AnswerTrace,
    ChainVerification as ChainVerification,
    Decision as Decision,
    DecisionOptionSchema as DecisionOptionSchema,
    DecisionSchema as DecisionSchema,
    Edge as Edge,
    Exploration as Exploration,
    ExploredParameter as ExploredParameter,
    Golden as Golden,
    Grant as Grant,
    ImpactReport as ImpactReport,
    Instance as Instance,
    InstanceSelection as InstanceSelection,
    InstanceWritePin as InstanceWritePin,
    Json as Json,
    KindColumn as KindColumn,
    KindManifest as KindManifest,
    LiveDeployment as LiveDeployment,
    Manifest as Manifest,
    MaterialReference as MaterialReference,
    PendingOption as PendingOption,
    PendingWorkItem as PendingWorkItem,
    ProvenanceEdge as ProvenanceEdge,
    QueryResult as QueryResult,
    RecordFilter as RecordFilter,
    RecordRow as RecordRow,
    ResolutionDraft as ResolutionDraft,
    Runnable as Runnable,
    Scope as Scope,
    ScopeFold as ScopeFold,
    TestSetVersion as TestSetVersion,
    utc_now as utc_now,
)

# --- the store's own names ---------------------------------------------------
from sp.store._actors import (
    _mint_api_key as _mint_api_key,
    _require_safe_actor_name as _require_safe_actor_name,
    _token_hash as _token_hash,
    ActorKind as ActorKind,
    ACTS as ACTS,
    IssuedActor as IssuedActor,
    LocalPolicyDecisionPoint as LocalPolicyDecisionPoint,
    ROLE_BUNDLES as ROLE_BUNDLES,
)
from sp.store._base import (
    _canonical as _canonical,
    _scope_chain as _scope_chain,
    AlreadyInitializedError as AlreadyInitializedError,
    GateRefusal as GateRefusal,
    POLICY_VERSION as POLICY_VERSION,
    ROOT_SCOPE as ROOT_SCOPE,
    SCHEMA as SCHEMA,
    SCHEMA_VERSION as SCHEMA_VERSION,
    SEEDED_KIND_MANIFESTS as SEEDED_KIND_MANIFESTS,
)
from sp.store._scopes import (
    _cascade_hits as _cascade_hits,
    _Hit as _Hit,
)
from sp.store._decisions import (
    SINGLE_OPTION_BY_ACT as SINGLE_OPTION_BY_ACT,
)
from sp.store._templates import (
    _EdgePlan as _EdgePlan,
    _InstantiationPlan as _InstantiationPlan,
    _InstantiationReceipts as _InstantiationReceipts,
)
from sp.store._connections import (
    close_open_connections as close_open_connections,
)
from sp.store._core import (
    GateStore as GateStore,
    initialize as initialize,
)
