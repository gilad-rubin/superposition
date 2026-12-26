# Hypercache — API surface + idioms

Part of the `hyperskill` skill; for the structured serialize/deserialize
component example see [examples.md](examples.md). Verified against source
v0.3.0 (`src/hypercache/`); docs: `docs/quickstart.md`, `docs/api.md`,
`docs/design.md` (unusually complete — trust them).

Async-aware, persistent caching for expensive PURE calls, inside components —
never in graphs, never for side-effecting writes. Fills `lru_cache`'s gaps:
async support, disk persistence, non-hashable inputs (dicts, Pydantic,
dataclasses, bytes).

## Public surface

```python
from hypercache import (
    cached, CachedMethod, CacheService, CachePolicy, CacheMode, use_cache_mode,
    CacheStore, MemoryStore, DiskCacheStore, RedisCacheStore,
    CacheEntry, CacheKey, CacheResult,
    serialize_structured_value, deserialize_structured_value,
    observe_cache, CacheObserver, CacheTelemetry,
)
```

## `@cached` — the one decorator (all keyword-only)

```python
class Embedder:
    cache: CacheService | None          # MUST be declared on the class (checked at decoration)

    def __init__(self, model: str):
        self.cache = CacheService.disk(Path(".cache/embedder"))
        self.model = model

    @cached(config=_embedder_cache_config)   # named fn returning {"model": self.model}
    def embed(self, text: str) -> list[float]: ...
```

Key kwargs: `version="v1"` (bump to invalidate en masse) · `config=`
(callable `(self) -> dict` of output-affecting instance state — **load-bearing**:
without it, two instances of the same class silently share entries; there is
deliberately NO magic `__cache_key__` method) · `exclude=frozenset({"request_id"})`
(volatile args that must not bust the key) · `inputs=` (override auto-capture) ·
`serialize=`/`deserialize=` (REQUIRED for Pydantic-model returns — disk can't
round-trip live objects; use `serialize_structured_value`/`deserialize_structured_value`).

Sync and async methods take the same decorator — async is detected at
decoration time. Decorated methods gain `.key_for(...)`, `.invalidate(...)`,
`.clear(...)`.

## Backends + policy

```python
cache = CacheService.memory()                # MemoryStore (LRU, max_entries=1024)
cache = CacheService.disk(Path("./cache"))   # DiskCacheStore via diskcache
cache = CacheService.redis("redis://...")    # RedisCacheStore; needs hypercache[redis]
```

`CachePolicy(ttl=, stale=, refresh_in_background=False, cache_none=False)`:
`ttl` and `stale` take a `timedelta` or seconds, and `stale` must be < `ttl`.
With `refresh_in_background=True`, a stale hit returns the stale value and
recomputes in the background. `None` results are not cached unless
`cache_none=True`.

To change the mode for some calls without touching the decorator, wrap them:

```python
with use_cache_mode(CacheMode.REFRESH):   # or CacheMode.BYPASS
    embedder.embed("hello")
```

`REFRESH` recomputes and writes the new value; `BYPASS` neither reads nor
writes the cache. The mode holds for the current thread or async task.

## Key semantics

`sha256(json({version, module.QualName, operation, config, inputs}))`.
`normalize()` handles dataclasses (`asdict`), Pydantic (`.model_dump()`),
`Path`→str, `bytes`→`{sha256,size}`, sets→sorted lists, dates, `Decimal`,
`UUID` and `Enum`; anything else raises `TypeError` — no silent fallback.

## Rules of use

- Cache ONLY pure expensive calls (`generate`, `generate_structured`,
  `embed_text`, `convert`, `search`). Never index/publish/delete/upload.
- Cache lives in the component; graphs stay cache-oblivious. (Hypergraph also
  has per-NODE opt-in caching — `@node(cache=True)` + a runner `cache=` — a
  separate mechanism at the graph layer; see [hypergraph.md](hypergraph.md).)
- Failed calls are not cached; retries happen on misses (SDK-native retries).
- Instance state → `config=`, always a named function, never inferred.
- Disk store for anything reused across restarts/processes (eval re-runs!);
  memory store for per-process hot paths.
- Telemetry: `with observe_cache(events.append): ...` yields hit/stale/wrote/
  mode per call; the hypergraph bridge surfaces these as `InnerCacheEvent`s
  inside graph runs with zero boilerplate.


## Structured returns — ruling (2026-07-20)

For pydantic/dataclass returns use `@cached(version=..., structured=True)` —
the sanctioned short spelling. Codec inference from return annotations was
implemented and deliberately REVERTED: no type-based behavior changes.
Explicit `serialize=`/`deserialize=` only for genuinely custom codecs.
