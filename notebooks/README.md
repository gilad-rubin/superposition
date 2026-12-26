# Notebook showcases

Runnable notebooks for the Superposition SDK, driven with
[Hypernote](https://github.com/gilad-rubin/hypernote).

| Notebook | Shows |
| --- | --- |
| [`01-record-spine-and-the-gate.ipynb`](01-record-spine-and-the-gate.ipynb) | `sp.connect` + `login` identity, registering a **Runnable**, the bracketless core loop (`configure()` mints the Resolution; any runner runs the instrumented runtime; the Run is a tagged trace read back by tag), the Manifest record spine (immutable, content-addressed), exact identity (code digest / effective fingerprint, PRD 0008), the Gate refusing an unauthorized act as typed `AuthorizationRefused`, a gated Decision (`ApprovalRequired.decision` -> `decide()` -> Instance Version), and a stale write refusing as typed `StaleSubject` naming both manifests. |
| [`02-scopes-and-variants.ipynb`](02-scopes-and-variants.ipynb) | A Scope tree, a SCOPED grant (authorized at a workspace, refused at root), `configure(scope=...)` as the one cascade-fold moment (override wins, untouched fields keep flowing from below, folded-layer provenance recorded), instantiating a second workspace from a template (structure cloned, content born empty-but-queryable), and the Pin / Seed modes: an upstream release parks an upgrade suggestion at the pin, a seeded copy never hears from upstream again. |
| [`03-content-and-revisions.ipynb`](03-content-and-revisions.ipynb) | Content bindings (`uses=`) frozen to exact Instance Versions, a **ContentRevision** when the content behind a pin changes, and an ingest that pauses for a **Decision** and resumes from it. |

## Running these notebooks

All three run entirely deterministically: no `OPENAI_API_KEY`, no live Phoenix service.
They use the in-process Gate pattern from `sp.local`
(`InProcessGateServer` + `InMemoryBridge`), the same harness as
`tests/test_two_workspace_journey.py`.

To re-run from a clean kernel:

```bash
uv run jupyter nbconvert --to notebook --execute --inplace \
    notebooks/01-record-spine-and-the-gate.ipynb \
    notebooks/02-scopes-and-variants.ipynb \
    notebooks/03-content-and-revisions.ipynb
```

(or interactively via Hypernote: `uv run hypernote setup serve --no-browser` then
`uv run hypernote restart-run-all notebooks/<name>.ipynb`.)

`notebooks/_routing_space.py` is a real importable module (not inline notebook code) that
notebook 02 imports its shared config space from -- required because `sp`'s exact-identity
machinery cannot inspect a class/function defined at notebook `__main__`
scope. Any future notebook that registers a Runnable with a dataclass-returning
space needs the same treatment: define it in a real file under `notebooks/`, import it in.
